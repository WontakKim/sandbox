import ContainerAPIClient
import ContainerBuild
import ContainerImagesServiceClient
import ContainerPersistence
import ContainerResource
import ContainerizationOCI
import Foundation
import Logging
import NIOPosix

private let system = ContainerSystemConfig()
private let client = ContainerClient()

private func verifyBlob(_ digest: String) async throws {
    guard let blob: Content = try await RemoteContentStoreClient().get(digest: digest),
          try "sha256:" + blob.digest().map({ String(format: "%02x", $0) }).joined() == digest else {
        throw BuildError("missing or corrupt Apple builder content: \(digest)")
    }
}

private func prepare(id: String, token: String, created: Int) async throws -> ContainerConfiguration {
    guard try await ClientHealthCheck.ping(timeout: .seconds(8)).apiServerVersion == "1.8.0" else {
        throw BuildError("expected Apple Container 1.8.0")
    }
    let image = try await ClientImage.fetch(reference: shim, platform: platform, containerSystemConfig: system)
    try await verifyBlob(image.digest)
    try await verifyShim(reference: image.reference, manifests: image.index().manifests)
    try await verifyBlob(shimManifest)
    let manifest = try await image.manifest(for: platform)
    for descriptor in [manifest.config] + manifest.layers {
        try await verifyBlob(descriptor.digest)
    }
    let environment = try await image.config(for: platform).config?.env ?? []
    let config = builderConfiguration(id: id, token: token, created: created, image: image.description, environment: environment)
    if try await client.list(filters: .init(ids: [id])).isEmpty {
        let kernel = try await ClientKernel.getDefaultKernel(for: .current)
        try await client.create(configuration: config, kernel: kernel, initImage: system.vminit.image)
    }
    try await verifyBuilder(client.get(id: id), expected: config, status: .stopped)
    return config
}

struct BuildRequest {
    let stage: String
    private let context: URL
    private let secrets: [String: Data]

    init(stage: String, contextPath: String, input: FileHandle) throws {
        secrets = try downloadSecrets(from: input, stage: stage)
        self.stage = "docker.io/" + stage
        context = URL(fileURLWithPath: contextPath)
    }

    func configuration(buildID: String) throws -> Builder.BuildConfig {
        Builder.BuildConfig(
            buildID: buildID, contentStore: RemoteContentStoreClient(), buildArgs: [], secrets: secrets, ssh: "",
            contextDir: context.path, dockerfile: try Data(contentsOf: context.appendingPathComponent("Containerfile")),
            dockerignore: nil, labels: [], noCache: false, platforms: [platform], terminal: nil, tags: [stage],
            target: "", quiet: false, exports: [try Builder.BuildExport(from: "type=oci")],
            cacheIn: [], cacheOut: [], pull: false, containerSystemConfig: system
        )
    }
}

private func exportImage(config: ContainerConfiguration, request: BuildRequest, directory: URL) async throws {
    let id = config.id
    let buildID = UUID().uuidString
    let guest = "/var/lib/container-builder-shim/exports/\(buildID)"
    // The shim opens out.tar but requires an existing export directory.
    let seed = directory.appendingPathComponent("seed")
    try Data().write(to: seed)
    try await verifyBuilder(client.get(id: id), expected: config, status: .running)
    try await client.copyIn(id: id, source: seed.path, destination: guest + "/.seed", createParents: true)
    let socket = try await client.dial(id: id, port: 8088)
    let builder = try await Builder(socket: socket, group: MultiThreadedEventLoopGroup.singleton,
                                    logger: Logger(label: "sbx-builder"))
    _ = try await builder.info()
    try await builder.build(request.configuration(buildID: buildID))
    try await verifyBuilder(client.get(id: id), expected: config, status: .running)
    try await client.copyOut(id: id, source: guest + "/out.tar", destination: directory.appendingPathComponent("out.tar").path)
    let cleanup = try await client.createProcess(
        containerId: id, processId: UUID().uuidString.lowercased(),
        configuration: ProcessConfiguration(executable: "/bin/rm", arguments: ["-rf", guest], environment: []),
        stdio: [nil, nil, nil]
    )
    try await cleanup.start()
    guard try await cleanup.wait() == 0 else { throw BuildError("could not remove guest export \(guest)") }
}

private func stop(_ config: ContainerConfiguration) async throws {
    try await verifyBuilder(client.get(id: config.id), expected: config, status: .running)
    try await client.stop(id: config.id)
    try await verifyBuilder(client.get(id: config.id), expected: config, status: .stopped)
}

package func runBuilder(
    _ args: [String], output standardOutput: FileHandle = .standardOutput, hostCAs: () throws -> Data = hostCABundle
) async throws {
    if args.count == 2, args[1] == "host-cas" {
        try standardOutput.write(contentsOf: hostCAs())
        return
    }
    guard args.count == 10, args[1] == "build", args[2].hasPrefix("/"), args[3].hasPrefix("/"),
          args[4].wholeMatch(of: /sbx-b-[a-f0-9]{32}/) != nil, args[5].wholeMatch(of: /[a-f0-9]{32}/) != nil,
          let created = Int(args[6]), args[7] == "--tag",
          args[8].wholeMatch(of: #/sbx/[a-z0-9-]+:(?:[0-9a-f]{64}-)?[0-9a-f]{32}/#) != nil else {
        throw BuildError("expected a private builder invocation from sbx")
    }
    let request = try BuildRequest(stage: args[8], contextPath: args[9], input: .standardInput)
    let stage = request.stage
    let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
    defer { try? FileManager.default.removeItem(at: directory) }
    let config = try await prepare(id: args[4], token: args[5], created: created)
    let network = Process()
    network.executableURL = URL(fileURLWithPath: args[3])
    network.arguments = [args[2], config.id]
    let output = Pipe()
    network.standardOutput = output
    defer {
        if network.isRunning {
            network.terminate()
            network.waitUntilExit()
        }
    }
    let process = try await client.bootstrap(id: config.id, stdio: [nil, nil, nil])
    try await process.start()
    do {
        try await verifyBuilder(client.get(id: config.id), expected: config, status: .running)
        try network.run()
        try waitForNetwork(output.fileHandleForReading, timeout: 35)
        guard network.isRunning else { throw BuildError("sbx-network exited during setup") }
        try await exportImage(config: config, request: request, directory: directory)
        guard network.isRunning else { throw BuildError("sbx-network exited during build") }
    } catch {
        try await stop(config)
        throw error
    }
    try await stop(config)
    let archive = directory.appendingPathComponent("out.tar")
    try verifyExport(archive, stage: stage)
    guard try await !ClientImage.list().contains(where: { $0.reference == stage || $0.reference == args[8] }) else {
        throw BuildError("staging image already exists: \(stage)")
    }
    let result = try await ClientImage.load(from: archive.path)
    guard result.rejectedMembers.isEmpty, result.images.map(\.reference) == [stage] else {
        throw BuildError("could not load isolated build: \(stage)")
    }
}
