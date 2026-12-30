import ContainerAPIClient
import ContainerResource
import ContainerizationError
import Foundation

enum RuntimeError: String, Error {
    case request = "expected a private runtime invocation from sbx"
    case generation = "cannot verify the pinned local Linux ARM64 image"
    case launch = "cannot verify the requested sandbox mounts"
    case inventory = "cannot verify exclusive disk ownership; check the Apple Container inventory"
    case invoke = "cannot confirm the workspace operation; verify the running VM before retrying"
    case service = "check that Apple Container 1.8.0 is running and its kernel and init image are available locally"
    case create = "cannot confirm creation of a stopped sandbox VM; verify the run before retrying"
    case disk = "cannot verify the private sandbox disk or its state directory"
}

struct Verification: Encodable {
    let state: String?
    let images: [String: ImageResource]?
    let instance: ManagedContainer?
}

@main
struct Runtime {
    static func main() async {
        var failure = RuntimeError.request
        do {
            guard CommandLine.arguments.count == 2 else { throw RuntimeError.request }
            // Only waitProcess has an SDK deadline. Bound input, dial, transfer and cleanup together.
            signal(SIGALRM, SIG_DFL)
            alarm(150)
            let operation = CommandLine.arguments[1]
            let framed = operation == "workspace-prepare" || operation == "workspace-release"
            let input = FileHandle.standardInput
            let request = try Request(operation: operation, data: input.readLimited(4 << 20, framed: framed))
            let disk = try Disk(home: ProcessInfo.processInfo.environment["HOME"] ?? "", sandbox: request.sandbox,
                                sealed: operation == "cache-detached")
            failure = .service
            let service = try await ClientHealthCheck.ping(timeout: .seconds(8))
            guard service.apiServerVersion == "1.8.0", service.appRoot.isFileURL else { throw RuntimeError.service }
            let containers = service.appRoot.appendingPathComponent("containers")
            let client = ContainerClient()
            func attachment(_ identity: DiskIdentity, _ owner: Owner? = nil,
                            images: [String: ImageResource]? = nil) async throws -> Verification {
                let listing = try await client.list()
                let state = try disk.attachment(identity, owner: owner, inventory: listing, containers: containers)
                var instance: ManagedContainer?
                if let owner {
                    let inspected: ContainerSnapshot?
                    do {
                        inspected = try await client.get(id: owner.run.id)
                    } catch let error as ContainerizationError where error.code == .notFound {
                        inspected = nil
                    }
                    try owner.launch.verify(run: owner.run, listed: listing.first { $0.id == owner.run.id }, inspected: inspected)
                    try disk.verify(identity)
                    if images != nil { instance = inspected.map(ManagedContainer.init) }
                }
                return Verification(state: state, images: images, instance: instance)
            }
            let output = FileHandle.standardOutput
            let encoder = JSONEncoder()
            encoder.outputFormatting = .sortedKeys
            func respond(_ message: Data) throws {
                guard message.count <= 4 << 20 else { throw RuntimeError.invoke }
                try output.write(contentsOf: message)
            }
            switch request.action {
            case .provision(let generation, let source):
                failure = .generation
                _ = try await generation.localImage()
                failure = .disk
                let identity: DiskIdentity
                if let source {
                    identity = try await disk.clone(source, inventory: client.list(), containers: containers)
                } else {
                    identity = try disk.provisionWorkspace()
                }
                failure = .inventory
                _ = try await attachment(identity)
                try respond(encoder.encode(identity))
            case .create(let identity, let owner):
                failure = .generation
                let image = try await owner.generation.localImage()
                failure = .service
                let system = try await ClientHealthCheck.loadContainerSystemConfig()
                let kernel = try await ClientKernel.getDefaultKernel(for: .current)
                // The server fetches init on a cache miss. Require its local platform before requesting creation.
                let initial = try await ClientImage.get(reference: system.vminit.image, containerSystemConfig: system)
                _ = try await initial.config(for: .current)
                failure = .inventory
                guard try await attachment(identity, owner).state == "absent" else { throw RuntimeError.inventory }
                let (config, options) = try owner.launch.creation(run: owner.run, disk: disk, image: image, system: system)
                failure = .create
                try await client.create(configuration: config, options: options, kernel: kernel, initImage: system.vminit.image)
                let created = try await client.get(id: config.id)
                guard created.networks.isEmpty, try encoder.encode(created.configuration) == encoder.encode(config),
                      try await attachment(identity, owner).state == "stopped" else { throw RuntimeError.create }
                try respond(encoder.encode(["state": "stopped"]))
            case .images(let pins):
                failure = .generation
                let images = try await localImages(pins)
                try respond(encoder.encode(Verification(state: nil, images: images, instance: nil)))
            case .verify(let identity, let owner, let pins):
                failure = .generation
                let images = pins.isEmpty ? nil : try await localImages(pins)
                failure = .inventory
                try await respond(encoder.encode(attachment(identity, owner, images: images)))
            case .guest(let identity, let owner, let guest):
                failure = .invoke
                let reply = try await guest.perform(verify: {
                    guard try await attachment(identity, owner).state == "running" else { throw RuntimeError.inventory }
                }, transfer: { transfer in
                    try await transfer.execute(client, run: owner.run, operation: guest.operation)
                }, authorize: {
                    try output.write(contentsOf: Data("ready\n".utf8))
                    guard try input.readLimited(7) == Data("invoke\n".utf8) else { throw RuntimeError.request }
                }, invoke: {
                    try await owner.run.invoke(operation: guest.operation, state: "running") { try await owner.run.connect(client) }
                })
                try respond(reply)
            case .invoke(let identity, let owner, let operation):
                failure = .inventory
                guard try await attachment(identity, owner).state == "running" else { throw RuntimeError.inventory }
                failure = .invoke
                try await owner.run.invoke(operation: operation, state: "running") { try await owner.run.connect(client) }
                failure = .inventory
                guard try await attachment(identity, owner).state == "running" else { throw RuntimeError.inventory }
                try respond(encoder.encode(["state": "completed"]))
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
        case provision(Generation, PreparedSource?)
        case create(DiskIdentity, Owner)
        case images([Generation])
        case verify(DiskIdentity, Owner?, [Generation])
        case invoke(DiskIdentity, Owner, String)
        case guest(DiskIdentity, Owner, GuestOperation)
    }

    private struct Fields: Decodable {
        let sandbox: String
        let generation: Generation?
        let workload: Generation?
        let base: Generation?
        let disk: DiskIdentity?
        let source: PreparedSource?
        let run: Run?
        let operation: String?
    }

    let sandbox: String
    let action: Action

    init(operation: String, data: Data) throws {
        let decoder = JSONDecoder()
        guard let object = try JSONSerialization.jsonObject(with: data) as? [String: Any] else { throw RuntimeError.request }
        let keys = Set(object.keys)
        let fields = try decoder.decode(Fields.self, from: data)
        sandbox = fields.sandbox
        if operation == "cache-detached" {
            guard keys == ["sandbox", "disk"], let disk = fields.disk, Disk.isCache(sandbox) else {
                throw RuntimeError.request
            }
            action = .verify(disk, nil, [])
            return
        }
        if operation != "workspace-detached" && fields.generation?.isWorkspaceAnchor != true {
            throw RuntimeError.request
        }
        func pins(_ required: Set<String>) throws -> [Generation] {
            guard let anchor = fields.generation, let workload = fields.workload, workload.isManaged else {
                throw RuntimeError.request
            }
            if let base = fields.base {
                guard keys == required.union(["workload", "base"]), base.isManaged,
                      !base.stage.hasPrefix("sbx/sbx-trust:"), workload.stage.hasPrefix("sbx/sbx-trust:") else {
                    throw RuntimeError.request
                }
                return [anchor, workload, base]
            }
            guard keys == required.union(["workload"]), !workload.stage.hasPrefix("sbx/sbx-trust:") else {
                throw RuntimeError.request
            }
            return [anchor, workload]
        }
        switch operation {
        case "workspace-images":
            action = .images(try pins(["sandbox", "generation"]))
        case "workspace-provision":
            let required: Set<String> = ["sandbox", "generation"]
            guard let generation = fields.generation,
                  keys == required || (keys == required.union(["source"]) && fields.source?.isValid == true) else {
                throw RuntimeError.request
            }
            action = .provision(generation, fields.source)
        case "workspace-detached":
            guard keys == ["sandbox", "disk"], let disk = fields.disk else { throw RuntimeError.request }
            action = .verify(disk, nil, [])
        case "workspace-create", "workspace-verify", "workspace-invoke", "workspace-inventory",
             "workspace-prepare", "workspace-release", "workspace-observe", "workspace-ack":
            guard let disk = fields.disk, let generation = fields.generation, let run = fields.run else { throw RuntimeError.request }
            try run.validate()
            let required: Set<String> = ["sandbox", "disk", "generation", "run", "workspace", "mounts", "ssh"]
            guard keys.isSuperset(of: required) else { throw RuntimeError.request }
            let owner = Owner(generation: generation, run: run, launch: try decoder.decode(Launch.self, from: data))
            if sandbox.hasPrefix("sbx-s-") {
                guard owner.launch.mounts.isEmpty, !owner.launch.ssh,
                      operation != "workspace-prepare", operation != "workspace-release" else { throw RuntimeError.request }
            }
            if operation == "workspace-create" {
                guard keys == required else { throw RuntimeError.request }
                action = .create(disk, owner)
            } else if operation == "workspace-invoke" {
                guard keys == required.union(["operation"]), let id = fields.operation,
                      id.wholeMatch(of: /[0-9a-f]{32}/) != nil else { throw RuntimeError.request }
                action = .invoke(disk, owner, id)
            } else if operation == "workspace-verify" {
                action = .verify(disk, owner, keys == required ? [] : try pins(required))
            } else {
                let process = operation == "workspace-prepare" || operation == "workspace-release"
                guard keys == required.union(process ? ["operation", "request"] : ["operation"]),
                      let id = fields.operation else { throw RuntimeError.request }
                let guest = try GuestOperation(action: String(operation.dropFirst("workspace-".count)), run: run,
                                               operation: id, request: object["request"] as? [String: Any])
                action = .guest(disk, owner, guest)
            }
        default:
            throw RuntimeError.request
        }
    }
}
