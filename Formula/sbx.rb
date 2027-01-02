class Sbx < Formula
  desc "Run project sandboxes in Linux VMs on Apple Silicon"
  # Begin stable release (scripts/release)
  url "https://github.com/WontakKim/sandbox/archive/dd7e976e14a78c75cb4105e75db4ef410dac34a5.tar.gz"
  version "0.11.0"
  sha256 "81dabbf6a6190abcda9aa561ee0470b66dfa5edd1b7b58ce10c5efac239cbf64"
  # End stable release
  head "file://#{File.dirname(__dir__)}", using: :git, branch: "main"

  depends_on "go" => :build
  depends_on arch: :arm64
  depends_on macos: :tahoe

  resource "protoc" do
    url "https://repo.maven.apache.org/maven2/com/google/protobuf/protoc/4.33.5/protoc-4.33.5-osx-aarch_64.exe",
        using: :nounzip
    sha256 "bb621b25a3dd7a1d0f431196f9249143f3992eb51d47891d5aaf935f5b583096"
  end

  resource "kata" do
    url "https://github.com/kata-containers/kata-containers/releases/download/4.5.0/kata-static-substrate-4.5.0-arm64.tar.zst",
        using: :nounzip
    sha256 "0d4f6e60f176226dc3419d0bfbf5670da596055a85f2009abaad424807f80ef6"
  end

  resource "alpine" do
    url "https://dl-cdn.alpinelinux.org/alpine/v3.25/releases/aarch64/alpine-minirootfs-3.25.1-aarch64.tar.gz",
        using: :nounzip
    sha256 "ec3045bc27d4fdb0a6f4405f7f8a71058477832225c03f853f062e949d442964"
  end

  resource "ubuntu" do
    url "https://cdimage.ubuntu.com/ubuntu-base/releases/24.04/release/ubuntu-base-24.04.5-base-arm64.tar.gz",
        using: :nounzip
    sha256 "a91d5a93010193712d346d761372b7c9db6dfcf093893161c64ca107f05914f2"
  end

  resource "runc" do
    url "https://github.com/opencontainers/runc/releases/download/v1.6.1/runc.arm64", using: :nounzip
    sha256 "ee5749fa3e7478e8579c4c74db8d83f1a3636ce89f9527a83b573b468ab6eca5"
  end

  resource "buildkit" do
    url "https://github.com/moby/buildkit/releases/download/v0.35.2/buildkit-v0.35.2.linux-arm64.tar.gz",
        using: :nounzip
    sha256 "57def7822b3159b49843bcce41adde80f5622d0f28352acd5779a082b6ab9eb1"
  end

  def install
    ENV["GOTOOLCHAIN"] = "local"
    (buildpath/"proto/.build").mkpath
    cp resource("protoc").cached_download, buildpath/"proto/.build/protoc"
    system "make", "proto"

    ENV["GOARCH"] = "arm64"
    ENV["GOOS"] = "darwin"
    ENV["CGO_ENABLED"] = "0"
    system "go", "build", "-mod=readonly", *std_go_args(output: libexec/"sbx"), "./cmd/cli"
    host = libexec/"sbx-host"
    system "env", "CGO_ENABLED=1", "go", "build", "-mod=readonly", *std_go_args(output: host), "./cmd/host"
    system "/usr/bin/codesign", "--force", "--sign", "-", "--entitlements", "signing/virtualization.entitlements", host

    guest = buildpath/"sbx-guest"
    system "env", "GOOS=linux", "go", "build", "-mod=readonly", *std_go_args(output: guest), "./cmd/guest"

    # The assembler verifies the raw downloads under their upstream filenames, not Homebrew cache names.
    inputs = buildpath/"system-inputs"
    resources.each do |source|
      next if source.name == "protoc"

      directory = inputs/source.name
      directory.mkpath
      cp source.cached_download, directory/File.basename(source.url)
    end
    system "make", "system-image", "GUEST=#{guest}", "SYSTEM_DIR=#{libexec}/system", "SYSTEM_INPUTS=#{inputs}"
    bin.install_symlink libexec/"sbx"
  end

  test do
    cli = bin/"sbx"
    assert_equal [cli], bin.children
    assert_predicate cli, :symlink?
    assert_equal libexec.realpath/"sbx", cli.realpath
    assert_predicate (libexec/"system").lstat, :directory?
    %w[sbx sbx-host system/kernel system/runtime.ext4 system/builder.ext4].each do |name|
      file = (libexec/name).lstat
      assert_predicate file, :file?
      assert_predicate file, :owned?
      assert_predicate file, :size?
      assert_equal 1, file.nlink
      assert_equal 0444, file.mode & 0777 if name.start_with?("system/")
    end

    home = testpath/"home"
    home.mkdir(0700)
    ENV["HOME"] = home.realpath.to_s
    ENV["PATH"] = testpath.to_s
    assert_match(/\Asbx \d+\.\d+\.\d+\z/, shell_output("#{cli} --version").strip)
    assert_match "sbx run", shell_output("#{cli} --help")

    # The project must not contain the Host's ~/.sbx state.
    project = testpath/"project"
    project.mkdir
    images = Dir.chdir(project) { JSON.parse(shell_output("#{cli} images --format json")) }
    expected = %w[claude codex pi ubuntu].map { |name| ["builtin", name, "available"] }
    assert_equal expected, images.map { |image| image.values_at("source", "name", "status") }.sort
  end
end
