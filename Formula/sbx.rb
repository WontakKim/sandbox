class Sbx < Formula
  desc "Run project sandboxes in Linux VMs on Apple Silicon"
  head "file://#{File.dirname(__dir__)}", using: :git, branch: "main"

  depends_on "go" => :build
  depends_on xcode: ["26.0", :build]
  depends_on arch: :arm64
  depends_on macos: :tahoe
  depends_on "container"
  depends_on "python@3.14"

  def install
    libexec.install "src/sbx"
    (bin/"sbx").write <<~PYTHON
      #!#{Formula["python@3.14"].opt_bin}/python3.14 -I
      import sys
      sys.path.insert(0, "#{libexec}")
      from sbx import main
      sys.exit(main())
    PYTHON

    cd "network" do
      go = Formula["go"].opt_bin/"go"
      system go, "build", *std_go_args(output: libexec/"sbx-network"), "."
      ENV["CGO_ENABLED"] = "0"
      ENV["GOOS"] = "linux"
      ENV["GOARCH"] = "arm64"
      system go, "build", *std_go_args(output: libexec/"sbx-network-guest"), "./guest"
    end

    cd "builder" do
      system "swift", "build", *std_swift_args, "--force-resolved-versions", "--product", "sbx-builder"
      libexec.install ".build/release/sbx-builder"
    end
    bin.install_symlink libexec/"sbx-network", libexec/"sbx-builder"
  end

  test do
    (testpath/"sbx.py").write "raise RuntimeError('imported sbx from the workspace')"
    ENV["PYTHONPATH"] = testpath.to_s
    images = shell_output("#{bin}/sbx images").lines(chomp: true)
    %w[ubuntu claude codex].each { |name| assert_includes images, "packaged #{name}" }

    assert_match "usage: sbx-network", shell_output("#{bin}/sbx-network 2>&1", 1)
    assert_match "expected a private builder invocation", shell_output("#{bin}/sbx-builder 2>&1", 1)
    guest = (bin/"sbx-network").realpath.dirname/"sbx-network-guest"
    assert_predicate guest, :executable?
    refute_path_exists bin/"sbx-network-guest"
  end
end
