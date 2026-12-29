class Sbx < Formula
  include Language::Python::Virtualenv

  desc "Run project sandboxes in Linux VMs on Apple Silicon"
  # Begin stable release (scripts/bottle.py)
  url "https://github.com/WontakKim/sandbox/archive/6cc2364eaea8f6d60bf8b64bd3ca71250b088c8e.tar.gz"
  version "0.5.0"
  sha256 "61ce56ae8edc5021e42594888ebf2002e351013ff7030d3dec327788dcdf1654"

  bottle do
    root_url "https://github.com/WontakKim/sandbox/releases/download/v0.5.0"
    sha256 cellar: :any_skip_relocation, arm64_tahoe: "48e96ba567265af6644aefe16ce03d0b00db4215af44b5e00ccbac84da7cb479"
  end
  # End stable release
  head "file://#{File.dirname(__dir__)}", using: :git, branch: "main"

  depends_on "go" => :build
  depends_on xcode: ["26.0", :build]
  depends_on arch: :arm64
  depends_on macos: :tahoe
  depends_on "container"
  depends_on "python@3.14"

  resource "markdown-it-py" do
    url "https://files.pythonhosted.org/packages/c9/31/5f0ac2f1a1c67423c995c731a11cd4ad05d081a2be969d74f868bdb9cc70/markdown_it_py-4.3.0-py3-none-any.whl"
    sha256 "7aa1511a46c39138de78d9eba92ce47e63124d8003fc98b3a351909e04239efa"
  end

  resource "mdurl" do
    url "https://files.pythonhosted.org/packages/b3/38/89ba8ad64ae25be8de66a6d463314cf1eb366222074cfda9ee839c56a4b4/mdurl-0.1.2-py3-none-any.whl"
    sha256 "84008a41e51615a49fc9966191ff91509e3c40b939176e643fd50a5c2196b8f8"
  end

  resource "pygments" do
    url "https://files.pythonhosted.org/packages/71/46/17f022dd3e953bf20a04a028a21ec746d942f8d2af30fa0f124fa0e6a684/pygments-2.21.0-py3-none-any.whl"
    sha256 "2363c69b61c4a97c838da3b130dcd6468f4848992b21a82f2a63ec34377137d9"
  end

  resource "pyyaml" do
    url "https://files.pythonhosted.org/packages/66/ec/304dd51200232a60c94fcc654368a8fa3af2b28f026f340d0121e2b801cb/pyyaml-6.0.5-cp314-cp314-macosx_11_0_arm64.whl"
    sha256 "cc7d000b00dad317f2a7498e5a1dad502aab02e1e174e6bd209e9c7b4eaece4b"
  end

  resource "rich" do
    url "https://files.pythonhosted.org/packages/82/3b/64d4899d73f91ba49a8c18a8ff3f0ea8f1c1d75481760df8c68ef5235bf5/rich-15.0.0-py3-none-any.whl"
    sha256 "33bd4ef74232fb73fe9279a257718407f169c09b78a87ad3d296f548e27de0bb"
  end

  guest_resources = proc do
    resource "containerd-static" do
      url "https://github.com/containerd/containerd/releases/download/v2.2.10/containerd-static-2.2.10-linux-arm64.tar.gz",
          using: :nounzip
      sha256 "6070f675c85cc24434d8e27979e6dba28650a5ebe3173573cf45256477496986"
    end

    resource "runc" do
      url "https://github.com/opencontainers/runc/releases/download/v1.6.1/runc.arm64", using: :nounzip
      sha256 "ee5749fa3e7478e8579c4c74db8d83f1a3636ce89f9527a83b573b468ab6eca5"
    end
  end
  head(&guest_resources)
  stable(&guest_resources) if stable.version && stable.version > Version.new("0.6.0")

  def install
    ENV["PIP_NO_INDEX"] = "1"
    venv = virtualenv_create(libexec, "python3.14", system_site_packages: false)
    # Homebrew infers the wheel filename only for universal wheels, not PyYAML's arm64 wheel.
    resources.each do |wheel|
      next if %w[containerd-static runc].include?(wheel.name)

      wheel.stage { venv.pip_install Pathname.pwd/wheel.downloader.basename }
    end
    libexec.install "src/sbx"
    (bin/"sbx").write <<~PYTHON
      #!#{libexec}/bin/python -I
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

    if build.head? || version > Version.new("0.6.0")
      system "bash", "src/guest/build.sh", libexec,
             resource("containerd-static").cached_download, resource("runc").cached_download
    end

    cd "src/builder" do
      system "swift", "build", *std_swift_args, "--force-resolved-versions"
      libexec.install ".build/release/sbx-builder", ".build/release/sbx-runtime"
    end
    bin.install_symlink libexec/"sbx-network", libexec/"sbx-builder", libexec/"sbx-runtime"
  end

  test do
    (testpath/"sbx.py").write "raise RuntimeError('imported sbx from the workspace')"
    (testpath/"sitecustomize.py").write <<~PYTHON
      from pathlib import Path
      Path(__file__).with_suffix(".ran").touch()
    PYTHON
    ENV["PYTHONPATH"] = testpath.to_s
    marker = testpath/"sitecustomize.ran"
    system "#{libexec}/bin/python", "-c", "pass"
    assert_path_exists marker
    marker.unlink

    (testpath/"container").write <<~SH
      #!/bin/sh
      [ "$*" = "image list --format json" ] || exit 1
      printf '[]'
    SH
    (testpath/"container").chmod 0755
    output = shell_output("HOME=#{testpath.realpath} PATH=#{testpath} #{bin}/sbx images")
    refute_path_exists marker
    images = output.lines(chomp: true).map { |line| line.split(/\s+/, 3) }
    assert_equal %w[NAME SOURCE STATUS], images.shift
    assert_equal %w[ubuntu claude codex].map { |name| [name, "packaged", "not built"] }, images

    assert_match "usage: sbx-network", shell_output("#{bin}/sbx-network 2>&1", 1)
    assert_match "expected a private builder invocation", shell_output("#{bin}/sbx-builder 2>&1", 1)
    assert_match "expected a private runtime invocation", shell_output("#{bin}/sbx-runtime 2>&1", 1)
    guest = (bin/"sbx-network").realpath.dirname/"sbx-network-guest"
    assert_predicate guest, :executable?
    refute_path_exists bin/"sbx-network-guest"
    if build.head? || version > Version.new("0.6.0")
      %w[sbx-guest containerd containerd-shim-runc-v2 runc].each do |name|
        helper = (bin/"sbx-runtime").realpath.dirname/name
        assert_predicate helper, :executable?
        assert_equal "\x7FELF", helper.binread(4)
        refute_path_exists bin/name
      end
    end
  end
end
