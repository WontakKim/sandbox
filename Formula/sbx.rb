class Sbx < Formula
  desc "Run project sandboxes in Linux VMs on Apple Silicon"
  # Begin stable release (scripts/bottle.py)
  url "https://github.com/WontakKim/sandbox/archive/00a61db5aaafc11a8b4c78b5b64b53b3205abec2.tar.gz"
  version "0.1.1"
  sha256 "34348d53671f8d85769e6ba7695d4d9ff65b9ae6ebb797bd42331fde0f621389"

  bottle do
    root_url "https://github.com/WontakKim/sandbox/releases/download/v0.1.1"
    sha256 cellar: :any_skip_relocation, arm64_tahoe: "59fe8848c0f9e767597d1be4b5f5d2a6c3cf4b1ebba2b3d027cf1c78288e1260"
  end
  # End stable release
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

    cd "src/network" do
      go = Formula["go"].opt_bin/"go"
      system go, "build", *std_go_args(output: libexec/"sbx-network"), "."
      ENV["CGO_ENABLED"] = "0"
      ENV["GOOS"] = "linux"
      ENV["GOARCH"] = "arm64"
      system go, "build", *std_go_args(output: libexec/"sbx-network-guest"), "./guest"
    end

    cd "src/builder" do
      system "swift", "build", *std_swift_args, "--force-resolved-versions", "--product", "sbx-builder"
      libexec.install ".build/release/sbx-builder"
    end
    bin.install_symlink libexec/"sbx-network", libexec/"sbx-builder"
  end

  test do
    (testpath/"sbx.py").write "raise RuntimeError('imported sbx from the workspace')"
    ENV["PYTHONPATH"] = testpath.to_s
    (testpath/"container").write <<~SH
      #!/bin/sh
      [ "$*" = "image list --format json" ] || exit 1
      printf '[]'
    SH
    (testpath/"container").chmod 0755
    output = shell_output("HOME=#{testpath.realpath} PATH=#{testpath} #{bin}/sbx images")
    images = output.lines(chomp: true).map { |line| line.split(/\s+/, 3) }
    assert_equal %w[NAME SOURCE STATUS], images.shift
    assert_equal %w[ubuntu claude codex].map { |name| [name, "packaged", "not built"] }, images

    assert_match "usage: sbx-network", shell_output("#{bin}/sbx-network 2>&1", 1)
    assert_match "expected a private builder invocation", shell_output("#{bin}/sbx-builder 2>&1", 1)
    guest = (bin/"sbx-network").realpath.dirname/"sbx-network-guest"
    assert_predicate guest, :executable?
    refute_path_exists bin/"sbx-network-guest"
  end
end
