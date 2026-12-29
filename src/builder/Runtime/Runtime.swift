import ContainerAPIClient
import ContainerResource
import Foundation

enum RuntimeError: String, Error {
    case request = "expected a private runtime invocation from sbx"
    case generation = "cannot verify the pinned local Linux ARM64 image"
    case launch = "cannot verify the requested sandbox mounts"
    case export = "cannot verify the stopped disk; check for occupied or unsafe mount points and free disk space"
    case inventory = "cannot verify exclusive disk ownership; check the Apple Container inventory"
    case invoke = "cannot confirm the workspace operation; verify the running VM before retrying"
    case service = "check that Apple Container 1.8.0 is running and its kernel and init image are available locally"
    case create = "cannot confirm creation of a stopped sandbox VM; verify the run before retrying"
    case disk = "cannot verify the private sandbox disk or its state directory"
    case clone = "cannot clone the disk; check for an existing disk and free space on the same APFS volume"
}

@main
struct Runtime {
    static func main() async {
        var failure = RuntimeError.request
        do {
            guard CommandLine.arguments.count == 2 else { throw RuntimeError.request }
            let data = try FileHandle.standardInput.readToEnd() ?? Data()
            let request = try Request(operation: CommandLine.arguments[1], data: data)
            // Only waitProcess has an SDK deadline. Bound the entire one-shot RPC, including dial and cleanup.
            if case .invoke = request.action {
                signal(SIGALRM, SIG_DFL)
                alarm(150)
            }
            let disk = try Disk(home: ProcessInfo.processInfo.environment["HOME"] ?? "", sandbox: request.sandbox)
            failure = .service
            let service = try await ClientHealthCheck.ping(timeout: .seconds(8))
            guard service.apiServerVersion == "1.8.0", service.appRoot.isFileURL else { throw RuntimeError.service }
            let containers = service.appRoot.appendingPathComponent("containers")
            let client = ContainerClient()
            func attachment(_ identity: DiskIdentity, _ owner: Owner? = nil) async throws -> String {
                try await disk.attachment(identity, owner: owner, inventory: client.list(), containers: containers)
            }
            let output = FileHandle.standardOutput
            let encoder = JSONEncoder()
            encoder.outputFormatting = .sortedKeys
            switch request.action {
            case .provision(let generation, let isWorkspace):
                failure = .generation
                let (image, _) = try await generation.localImage()
                let identity: DiskIdentity
                if isWorkspace {
                    failure = .disk
                    identity = try disk.provisionWorkspace()
                } else {
                    identity = try await disk.provision(image.getCreateSnapshot(platform: platform))
                }
                failure = .inventory
                _ = try await attachment(identity)
                try output.write(contentsOf: encoder.encode(identity))
            case .create(let identity, let owner, let launch):
                failure = .generation
                let (image, startup) = try await owner.generation.localImage()
                failure = .service
                let system = try await ClientHealthCheck.loadContainerSystemConfig()
                let kernel = try await ClientKernel.getDefaultKernel(for: .current)
                // The server fetches init on a cache miss. Require its local platform before requesting creation.
                let initial = try await ClientImage.get(reference: system.vminit.image, containerSystemConfig: system)
                _ = try await initial.config(for: .current)
                failure = .inventory
                guard try await attachment(identity, owner) == "absent" else { throw RuntimeError.inventory }
                let (config, options) = try launch.creation(owner: owner, disk: disk, image: image.description,
                                                            startup: startup, system: system)
                failure = .create
                try await client.create(configuration: config, options: options, kernel: kernel, initImage: system.vminit.image)
                let created = try await client.get(id: config.id)
                guard created.networks.isEmpty, try encoder.encode(created.configuration) == encoder.encode(config),
                      try await attachment(identity, owner) == "stopped" else { throw RuntimeError.create }
                try output.write(contentsOf: encoder.encode(["state": "stopped"]))
            case .verify(let identity, let owner):
                failure = .inventory
                let state = try await attachment(identity, owner)
                try output.write(contentsOf: encoder.encode(["state": state]))
            case .invoke(let identity, let owner, let operation):
                failure = .inventory
                let state = try await attachment(identity, owner)
                failure = .invoke
                try await owner.run.invoke(operation: operation, state: state) { try await owner.run.connect(client) }
                failure = .inventory
                guard try await attachment(identity, owner) == "running" else { throw RuntimeError.inventory }
                try output.write(contentsOf: encoder.encode(["state": "completed"]))
            case .export(let identity, let targets):
                failure = .inventory
                _ = try await attachment(identity)
                failure = .export
                try disk.export(identity, targets: targets, output: output)
                failure = .inventory
                _ = try await attachment(identity)
            }
        } catch {
            let message = (error as? RuntimeError) ?? failure
            FileHandle.standardError.write(Data("sbx-runtime: \(message.rawValue)\n".utf8))
            exit(1)
        }
    }
}

struct Request {
    enum Action {
        case provision(Generation, isWorkspace: Bool)
        case create(DiskIdentity, Owner, Launch)
        case verify(DiskIdentity, Owner?)
        case invoke(DiskIdentity, Owner, String)
        case export(DiskIdentity, [String])
    }

    private struct Fields: Decodable {
        let sandbox: String
        let generation: Generation?
        let disk: DiskIdentity?
        let run: Run?
        let operation: String?
        let targets: [String]?
    }

    let sandbox: String
    let action: Action

    init(operation: String, data: Data) throws {
        let decoder = JSONDecoder()
        guard let object = try JSONSerialization.jsonObject(with: data) as? [String: Any] else { throw RuntimeError.request }
        let keys = Set(object.keys)
        let fields = try decoder.decode(Fields.self, from: data)
        sandbox = fields.sandbox
        let isWorkspace = operation.hasPrefix("workspace-")
        if isWorkspace && operation != "workspace-detached" && fields.generation?.isWorkspaceAnchor != true {
            throw RuntimeError.request
        }
        switch operation {
        case "provision", "workspace-provision":
            guard keys == ["sandbox", "generation"], let generation = fields.generation else { throw RuntimeError.request }
            action = .provision(generation, isWorkspace: isWorkspace)
        case "detached", "workspace-detached":
            guard keys == ["sandbox", "disk"], let disk = fields.disk else { throw RuntimeError.request }
            action = .verify(disk, nil)
        case "export":
            guard keys == ["sandbox", "disk", "targets"], let disk = fields.disk, let targets = fields.targets else {
                throw RuntimeError.request
            }
            action = .export(disk, targets)
        case "create", "verify", "workspace-create", "workspace-verify", "workspace-invoke":
            guard let disk = fields.disk, let generation = fields.generation, let run = fields.run else { throw RuntimeError.request }
            try run.validate()
            let owner = Owner(generation: generation, run: run, isWorkspace: isWorkspace)
            let required: Set<String> = ["sandbox", "disk", "generation", "run"]
            if operation == "create" || operation == "workspace-create" {
                guard keys == required.union(["workspace", "mounts", "ssh"]) else { throw RuntimeError.request }
                action = .create(disk, owner, try decoder.decode(Launch.self, from: data))
            } else if operation == "workspace-invoke" {
                guard keys == required.union(["operation"]), let id = fields.operation,
                      id.wholeMatch(of: /[0-9a-f]{32}/) != nil else { throw RuntimeError.request }
                action = .invoke(disk, owner, id)
            } else {
                guard keys == required else { throw RuntimeError.request }
                action = .verify(disk, owner)
            }
        default:
            throw RuntimeError.request
        }
    }
}
