import ContainerPersistence
import ContainerResource
import ContainerizationOCI
import Foundation
import Testing
@testable import SandboxRuntime

private let generation = Generation(
    stage: "sbx/ubuntu:" + String(repeating: "a", count: 32),
    identity: .init(index: "sha256:" + String(repeating: "b", count: 64),
                    manifest: "sha256:" + String(repeating: "c", count: 64),
                    layers: ["sha256:" + String(repeating: "e", count: 64)], command: ["/bin/bash"]))
private let run = Run(id: "sbx-r-" + String(repeating: "2", count: 32), token: String(repeating: "d", count: 64),
                      project: String(repeating: "f", count: 64))
private let image = ImageDescription(
    reference: "docker.io/" + generation.stage,
    descriptor: Descriptor(mediaType: "application/vnd.oci.image.index.v1+json", digest: generation.identity.index, size: 321))
private let arm = Platform(arch: "arm64", os: "linux", variant: "v8")
private let startup = ImageConfig(user: "sandbox", env: ["HOME=/home/sandbox", "PATH=/usr/bin:/bin", "LANG=C"], cmd: ["/bin/bash"])

@Test func runtimeAcceptsOnlyScopedRequests() throws {
    let sandbox = "sbx-p-" + String(repeating: "1", count: 32)
    let disk: [String: Any] = ["sandbox": sandbox, "disk": ["device": 1, "inode": 2]]
    let generationFields: [String: Any] = ["stage": generation.stage, "identity": [
        "index": generation.identity.index, "manifest": generation.identity.manifest,
        "layers": generation.identity.layers, "command": generation.identity.command,
    ] as [String: Any]]
    var fields = disk
    fields["generation"] = generationFields
    fields["run"] = ["id": run.id, "token": run.token, "project": run.project]
    func decode(_ operation: String, _ fields: [String: Any]) throws {
        _ = try Request(operation: operation, data: JSONSerialization.data(withJSONObject: fields))
    }
    try decode("workspace-provision", ["sandbox": sandbox, "generation": generationFields])
    let key = String(repeating: "a", count: 64)
    let workspace = "workspace/workspace-" + String(key.prefix(48))
    var clone: [String: Any] = ["sandbox": sandbox, "generation": generationFields]
    for scope in ["builtin", "global/ruby", workspace] {
        clone["source"] = ["bundle": "\(scope)/\(key)", "disk": disk["disk"]!]
        try decode("workspace-provision", clone)
    }
    for scope in ["../runtime", "global/..", "global/a/b", "workspace/invalid", "builtin/"] {
        clone["source"] = ["bundle": "\(scope)/\(key)", "disk": disk["disk"]!]
        #expect(throws: RuntimeError.request) { try decode("workspace-provision", clone) }
    }
    try decode("workspace-detached", disk)
    for name in ["builtin/\(key)", "global/ruby/\(key)", "\(workspace)/\(key)", "sbx-s-" + String(key.prefix(32))] {
        var cache = disk
        cache["sandbox"] = name
        try decode("cache-detached", cache)
        cache["generation"] = generationFields
        #expect(throws: RuntimeError.request) { try decode("cache-detached", cache) }
    }
    for name in [sandbox, "../\(key)", "global/../\(key)", "builtin/short", "sbx-s-"] {
        var foreign = disk
        foreign["sandbox"] = name
        #expect(throws: RuntimeError.request) { try decode("cache-detached", foreign) }
    }
    #expect(throws: RuntimeError.request) { try decode("workspace-provision", fields) }
    #expect(throws: RuntimeError.request) { try decode("workspace-detached", fields) }
    var custom = generationFields
    custom["stage"] = "sbx/custom:" + String(repeating: "a", count: 32)
    #expect(throws: RuntimeError.request) { try decode("workspace-provision", ["sandbox": sandbox, "generation": custom]) }
    var trust = generationFields
    trust["stage"] = "sbx/sbx-trust:" + String(repeating: "d", count: 64) + "-" + String(repeating: "e", count: 32)
    #expect(throws: RuntimeError.request) { try decode("workspace-provision", ["sandbox": sandbox, "generation": trust]) }
    let cold: [String: Any] = ["sandbox": sandbox, "generation": generationFields, "workload": custom]
    try decode("workspace-images", cold)
    #expect(throws: RuntimeError.request) { try decode("workspace-images", fields) }
    #expect(throws: RuntimeError.request) { try decode("workspace-verify", fields) }
    #expect(throws: RuntimeError.request) { try decode("workspace-create", fields) }
    fields["workspace"] = "/workspace"
    fields["mounts"] = []
    fields["ssh"] = false
    var seed = fields
    seed["sandbox"] = "sbx-s-" + String(sandbox.suffix(32))
    try decode("workspace-create", seed)
    seed["ssh"] = true
    #expect(throws: RuntimeError.request) { try decode("workspace-create", seed) }
    seed["ssh"] = false
    seed["mounts"] = [["source": "/data", "destination": "/mnt/data", "writable": false, "kind": "directory"]]
    #expect(throws: RuntimeError.request) { try decode("workspace-create", seed) }
    var combined = fields
    combined["workload"] = trust
    combined["base"] = custom
    let check = try Request(operation: "workspace-verify", data: JSONSerialization.data(withJSONObject: combined))
    guard case .verify(_, _, let pins) = check.action else { throw RuntimeError.request }
    let expectedStages = try [generation.stage, #require(trust["stage"] as? String), #require(custom["stage"] as? String)]
    #expect(Set(pins.map(\.stage)) == Set(expectedStages))
    combined["base"] = nil
    #expect(throws: RuntimeError.request) { try decode("workspace-verify", combined) }
    let verify = try Request(operation: "workspace-verify", data: JSONSerialization.data(withJSONObject: fields))
    guard case .verify(_, let owner?, let images) = verify.action else { throw RuntimeError.request }
    #expect(images.isEmpty && owner.launch.workspace == "/workspace")
    #expect(owner.run.id == run.id && owner.run.labels == run.labels && owner.generation.stage == generation.stage)
    var invalid = fields
    invalid["generation"] = custom
    #expect(throws: RuntimeError.request) { try decode("workspace-verify", invalid) }
    var incomplete = generationFields
    var identity = try #require(incomplete["identity"] as? [String: Any])
    identity["layers"] = []
    incomplete["identity"] = identity
    invalid["generation"] = incomplete
    #expect(throws: RuntimeError.request) { try decode("workspace-verify", invalid) }
    #expect(throws: RuntimeError.request) { try decode("workspace-invoke", fields) }
    var invoke = fields
    let operation = String(repeating: "a", count: 32)
    for bad in ["", operation.uppercased(), operation + "0", "../" + operation] {
        invoke["operation"] = bad
        #expect(throws: RuntimeError.request) { try decode("workspace-invoke", invoke) }
    }
    invoke["operation"] = operation
    let request = try Request(operation: "workspace-invoke", data: JSONSerialization.data(withJSONObject: invoke))
    guard case .invoke(let identity, let caller, let id) = request.action else { throw RuntimeError.request }
    #expect(identity.device == 1 && identity.inode == 2 && id == operation)
    #expect(caller.run.id == run.id && caller.run.labels == run.labels && caller.generation.stage == generation.stage)
    for action in ["inventory", "observe", "ack"] {
        try decode("workspace-" + action, invoke)
        var extra = invoke
        extra["request"] = ["action": "shutdown"]
        #expect(throws: RuntimeError.request) { try decode("workspace-" + action, extra) }
    }
    for action in ["prepare", "release"] {
        var body: [String: Any] = ["action": action, "generation": String(run.id.dropFirst(6)), "container": operation,
                                   "process": String(repeating: "b", count: 32)]
        if action == "prepare" {
            body["args"] = ["/bin/bash", "-c", "private argument"]
            body["env"] = ["CARRIER": "private value"]
        }
        var message = invoke
        message["request"] = body
        try decode("workspace-" + action, message)
        var seedProcess = message
        seedProcess["sandbox"] = seed["sandbox"]
        #expect(throws: RuntimeError.request) { try decode("workspace-" + action, seedProcess) }
        var changes: [[String: Any]] = [["action": "shutdown"], ["generation": "other"], ["process": operation],
                                        ["container": "../task"], ["script": "arbitrary"]]
        if action == "prepare" {
            changes += [["args": []], ["args": ["true\0"]], ["args": [String(repeating: "x", count: 1 << 20)]],
                        ["env": ["PATH": "/tmp"]], ["env": ["A=B": "x"]], ["env": ["X": "bad\0"]]]
        } else {
            changes += [["args": ["true"]], ["env": [:]]]
        }
        for change in changes {
            message["request"] = body.merging(change) { _, value in value }
            #expect(throws: RuntimeError.request) { try decode("workspace-" + action, message) }
        }
    }
    invoke["args"] = ["/bin/sh"]
    #expect(throws: RuntimeError.request) { try decode("workspace-invoke", invoke) }
    #expect(throws: RuntimeError.self) { try decode("delete", disk) }
    #expect(throws: RuntimeError.request) { try decode("workspace-verify", disk) }
    let create = try Request(operation: "workspace-create", data: JSONSerialization.data(withJSONObject: fields))
    guard case .create(_, let anchor) = create.action else { throw RuntimeError.request }
    #expect(anchor.run.id == run.id && anchor.run.labels == run.labels && anchor.generation.stage == generation.stage)
    fields["rootFsOverride"] = "/arbitrary/file"
    #expect(throws: RuntimeError.request) { try decode("workspace-create", fields) }
    fields["rootFsOverride"] = nil
    for key in ["id", "token", "project"] {
        var invalid = ["id": run.id, "token": run.token, "project": run.project]
        invalid[key] = "foreign"
        fields["run"] = invalid
        #expect(throws: RuntimeError.request) { try decode("workspace-create", fields) }
    }
}

@Test func workspaceLaunchUsesAnIndependentAnchorAndDataBlock() throws {
    let manager = FileManager.default
    let home = manager.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    let state = home.appendingPathComponent(".sbx/state")
    try manager.createDirectory(at: state, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    defer { try? manager.removeItem(at: home) }
    let workspace = home.appendingPathComponent("project")
    try manager.createDirectory(at: workspace, withIntermediateDirectories: false)
    let note = home.appendingPathComponent("note")
    try Data().write(to: note)
    let sandbox = "sbx-p-" + String(repeating: "a", count: 32)
    let disk = try Disk(home: home.path, sandbox: sandbox)
    let launch = Launch(workspace: workspace.path, mounts: [
        .init(source: workspace.path, destination: "/mnt/data", kind: .directory, writable: false),
        .init(source: note.path, destination: "/home/sandbox/note", kind: .file, writable: true),
    ], ssh: true)
    let (config, options) = try launch.creation(run: run, disk: disk, image: image, system: .init())
    #expect(options.rootFsOverride == nil && !options.autoRemove)
    #expect(config.image.digest == generation.identity.index && config.labels == run.labels)
    #expect(config.networks.isEmpty && config.publishedPorts.isEmpty && config.publishedSockets.isEmpty)
    #expect(config.dns?.nameservers == ["192.168.127.1"] && config.capAdd == ["CAP_NET_ADMIN"] && config.capDrop.isEmpty)
    #expect(config.useInit && config.ssh && !config.readOnly && config.stopSignal == nil)
    #expect(config.readonlyPaths?.contains("/workspace/.sbx") == true)
    #expect(config.initProcess.user == .raw(userString: "sandbox") && config.initProcess.workingDirectory == "/workspace")
    #expect(config.initProcess.executable == "/usr/bin/sleep" && config.initProcess.arguments == ["infinity"])
    #expect(config.initProcess.environment == ["HOME=/home/sandbox", "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"])
    #expect(config.mounts.map(\.destination) == ["/home/sandbox/note", "/workspace", "/mnt/data", "/run/sbx-data"])
    #expect(config.mounts.dropLast().map(\.options) == [[], [], ["ro"]])
    let block = try #require(config.mounts.last)
    let actual = try JSONSerialization.jsonObject(with: JSONEncoder().encode(block)) as? NSDictionary
    let directory = try #require(realpath(home.path, nil))
    defer { free(directory) }
    let expected: NSDictionary = [
        "type": ["block": ["format": "ext4", "cache": ["on": [:]], "sync": ["fsync": [:]]] as [String: Any]],
        "source": String(cString: directory) + "/.sbx/runtime/" + sandbox + "/disk.ext4",
        "destination": "/run/sbx-data", "options": [],
    ]
    #expect(actual == expected)
    for target in ["/opt", "/opt/sbx", "/run/sbx-data", "/mnt/../opt/sbx"] {
        let unsafe = Launch(workspace: workspace.path, mounts: [
            .init(source: workspace.path, destination: target, kind: .directory, writable: true),
        ], ssh: false)
        #expect(throws: RuntimeError.launch) {
            try unsafe.creation(run: run, disk: disk, image: image, system: .init())
        }
    }
}

@Test func workspaceRequiresExclusiveDataAndAnIndependentImageRoot() throws {
    let manager = FileManager.default
    let home = manager.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    let state = home.appendingPathComponent(".sbx/state")
    try manager.createDirectory(at: state, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    defer { try? manager.removeItem(at: home) }
    let disk = try Disk(home: home.path, sandbox: "sbx-p-" + String(repeating: "a", count: 32))
    let identity = try disk.provisionWorkspace()
    let launch = Launch(workspace: home.appendingPathComponent("project").path, mounts: [], ssh: false)
    let owner = Owner(generation: generation, run: run, launch: launch)
    let containers = home.appendingPathComponent("containers")
    try manager.createDirectory(at: containers, withIntermediateDirectories: false)
    func verify(_ snapshots: [ContainerSnapshot], as expected: Owner? = owner) throws -> String {
        try disk.attachment(identity, owner: expected, inventory: snapshots, containers: containers)
    }
    #expect(try verify([]) == "absent")
    let path = containers.appendingPathComponent(run.id)
    try manager.createDirectory(at: path, withIntermediateDirectories: false)
    let bundle = ContainerResource.Bundle(path: path)
    let snapshot = home.appendingPathComponent("snapshots/" + String(repeating: "c", count: 64) + "/snapshot")
    try manager.createDirectory(at: snapshot.deletingLastPathComponent(), withIntermediateDirectories: true)
    try Data("anchor".utf8).write(to: snapshot)
    let root = Filesystem.block(format: "ext4", source: snapshot.path, destination: "/", options: [])
    let block = Filesystem.block(format: "ext4", source: disk.path, destination: "/run/sbx-data", options: [])
    let workspace = Filesystem.virtiofs(source: home.appendingPathComponent("project").path, destination: "/workspace", options: [])
    var config = ContainerConfiguration(id: run.id, image: image, process: .init(
        executable: "/usr/bin/sleep", arguments: ["infinity"],
        environment: ["HOME=/home/sandbox", "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"],
        workingDirectory: "/workspace", user: .raw(userString: "sandbox")))
    config.labels = run.labels
    config.platform = arm
    config.mounts = [workspace, block]
    config.useInit = true
    config.capAdd = ["CAP_NET_ADMIN"]
    config.readonlyPaths = ["/workspace/.sbx"]
    config.dns = .init(nameservers: ["192.168.127.1"])
    let stopped = ContainerSnapshot(configuration: config, status: .stopped, networks: [])
    var running = stopped
    running.status = .running
    let options = ContainerCreateOptions(autoRemove: false)
    let dataAsRoot = Filesystem.block(format: "ext4", source: disk.path, destination: "/", options: [])
    let override = ContainerCreateOptions(autoRemove: false, rootFsOverride: dataAsRoot)
    func store(_ row: ContainerSnapshot, imageRoot: Filesystem? = root, using creation: ContainerCreateOptions = options,
               path: URL? = nil) throws {
        let directory = containers.appendingPathComponent(row.id)
        let encoder = JSONEncoder()
        var runtime = ["path": (path ?? directory).absoluteString,
                       "containerConfiguration": try JSONSerialization.jsonObject(with: encoder.encode(row.configuration)),
                       "options": try JSONSerialization.jsonObject(with: encoder.encode(creation))]
        if let imageRoot {
            runtime["containerRootFilesystem"] = try JSONSerialization.jsonObject(with: encoder.encode(imageRoot))
        }
        try JSONSerialization.data(withJSONObject: runtime).write(to: directory.appendingPathComponent("runtime-configuration.json"))
    }
    try store(stopped, using: override)
    #expect(throws: RuntimeError.inventory) { try verify([stopped]) }
    try store(stopped, imageRoot: dataAsRoot)
    #expect(throws: RuntimeError.inventory) { try verify([stopped]) }
    try store(stopped, using: .init(autoRemove: true))
    #expect(throws: RuntimeError.inventory) { try verify([stopped]) }
    try store(stopped, path: home)
    #expect(throws: RuntimeError.inventory) { try verify([stopped]) }
    try store(stopped)
    #expect(throws: RuntimeError.inventory) { try verify([]) }
    #expect(try verify([stopped]) == "stopped")
    #expect(throws: RuntimeError.inventory) { try verify([stopped], as: nil) }
    #expect(throws: RuntimeError.inventory) { try verify([running]) }
    try bundle.set(configuration: config)
    #expect(throws: RuntimeError.inventory) { try verify([stopped]) }
    try bundle.write(filename: "options.json", value: options)
    try bundle.setContainerRootFs(fs: dataAsRoot)
    #expect(throws: RuntimeError.inventory) { try verify([running]) }
    try bundle.setContainerRootFs(fs: root)
    #expect(throws: RuntimeError.inventory) { try verify([running]) }
    let clone = Filesystem.block(format: "ext4", source: bundle.containerRootfsBlock.path, destination: "/", options: [])
    try bundle.setContainerRootFs(fs: clone)
    try manager.createSymbolicLink(atPath: clone.source, withDestinationPath: disk.path)
    #expect(throws: RuntimeError.inventory) { try verify([running]) }
    try manager.removeItem(atPath: clone.source)
    try bundle.cloneContainerRootFs(cloning: root)
    try manager.removeItem(at: snapshot)
    #expect(try verify([running]) == "running")
    #expect(try verify([stopped]) == "stopped")
    try launch.verify(run: run, listed: running, inspected: running)
    let combined = Verification(state: "running", images: [:], instance: ManagedContainer(running))
    let bytes: Data = try JSONEncoder().encode(combined)
    let response = try JSONSerialization.jsonObject(with: bytes) as? [String: Any]
    let instance = try #require(response?["instance"] as? [String: Any])
    #expect(instance["id"] as? String == run.id)
    #expect((instance["status"] as? [String: Any])?["state"] as? String == "running")
    #expect((instance["configuration"] as? [String: Any])?["labels"] as? [String: String] == run.labels)
    try launch.verify(run: run, listed: stopped, inspected: stopped)
    try launch.verify(run: run, listed: nil, inspected: nil)
    #expect(throws: RuntimeError.inventory) { try launch.verify(run: run, listed: nil, inspected: running) }
    #expect(throws: RuntimeError.inventory) { try launch.verify(run: run, listed: running, inspected: nil) }
    #expect(throws: RuntimeError.inventory) { try launch.verify(run: run, listed: running, inspected: stopped) }
    var drift = running
    drift.configuration.labels = [:]
    #expect(throws: RuntimeError.inventory) { try launch.verify(run: run, listed: running, inspected: drift) }
    for change: (inout ContainerConfiguration) -> Void in [
        { $0.ssh = true }, { $0.mounts[0].source += "-other" }, { $0.mounts[0].options = ["ro"] },
        { $0.mounts.insert(workspace, at: 0) }, { $0.readonlyPaths = ["/workspace", "/workspace/.sbx"] },
        { $0.dns = .init(nameservers: ["192.168.127.1"], searchDomains: ["example"]) },
    ] {
        var changed = running
        change(&changed.configuration)
        #expect(throws: RuntimeError.inventory) { try launch.verify(run: run, listed: changed, inspected: changed) }
    }
    for mismatch in [
        Run(id: run.id, token: String(repeating: "a", count: 64), project: run.project),
        Run(id: run.id, token: run.token, project: String(repeating: "b", count: 64)),
    ] {
        try mismatch.validate()
        let expected = Owner(generation: generation, run: mismatch, launch: launch)
        #expect(throws: RuntimeError.inventory) { try verify([running], as: expected) }
    }
    var unlabeled = running
    unlabeled.configuration.labels = [:]
    try store(unlabeled)
    try bundle.set(configuration: unlabeled.configuration)
    #expect(throws: RuntimeError.inventory) { try verify([unlabeled]) }
    try store(running)
    try bundle.set(configuration: config)
    try bundle.write(filename: "options.json", value: override)
    #expect(throws: RuntimeError.inventory) { try verify([running]) }
    try bundle.write(filename: "options.json", value: options)
    var readOnly = block
    readOnly.options = ["ro"]
    var hidden = workspace
    hidden.destination = "/opt/sbx"
    let link = home.appendingPathComponent("private")
    try manager.createSymbolicLink(at: link, withDestinationURL: state)
    let exposure = Filesystem.virtiofs(source: link.path, destination: "/mnt/files", options: [])
    for mounts in [[workspace], [workspace, block, block], [workspace, readOnly], [workspace, hidden, block],
                   [workspace, exposure, block]] {
        var invalid = running
        invalid.configuration.mounts = mounts
        try store(invalid)
        try bundle.set(configuration: invalid.configuration)
        #expect(throws: RuntimeError.inventory) { try verify([invalid]) }
    }
    var unsafe = running
    unsafe.configuration.capAdd = ["ALL"]
    try store(unsafe)
    try bundle.set(configuration: unsafe.configuration)
    #expect(throws: RuntimeError.inventory) { try verify([unsafe]) }
    unsafe = running
    unsafe.configuration.initProcess.environment.append("LD_PRELOAD=/workspace/inject")
    try store(unsafe)
    try bundle.set(configuration: unsafe.configuration)
    #expect(throws: RuntimeError.inventory) { try verify([unsafe]) }
    unsafe = running
    unsafe.configuration.stopSignal = "SIGKILL"
    try store(unsafe)
    try bundle.set(configuration: unsafe.configuration)
    #expect(throws: RuntimeError.inventory) { try verify([unsafe]) }
    try store(running)
    try bundle.set(configuration: config)
    var peer = stopped
    peer.configuration.id = "peer"
    peer.configuration.labels = [:]
    peer.configuration.mounts = []
    let peerPath = containers.appendingPathComponent(peer.id)
    try manager.createDirectory(at: peerPath, withIntermediateDirectories: false)
    try store(peer)
    #expect(try verify([peer, running]) == "running")
    let alias = home.appendingPathComponent("alias")
    try manager.createSymbolicLink(atPath: alias.path, withDestinationPath: disk.path)
    var peerRoot = root
    peerRoot.source = peerPath.appendingPathComponent("independent.ext4").path
    try Data("independent".utf8).write(to: URL(filePath: peerRoot.source))
    try store(peer, imageRoot: nil, using: .init(autoRemove: false, rootFsOverride: peerRoot))
    #expect(try verify([peer, running]) == "running")
    var aliasedRoot = peerRoot
    aliasedRoot.source = alias.path
    var stale = peer
    stale.configuration.mounts = [aliasedRoot]
    #expect(throws: RuntimeError.inventory) { try verify([running, stale]) }
    try store(peer, imageRoot: nil, using: .init(autoRemove: false, rootFsOverride: aliasedRoot))
    #expect(throws: RuntimeError.inventory) { try verify([running, peer]) }
    try store(peer)
    stale.configuration.mounts = [.block(format: "ext4", source: alias.path, destination: "/data", options: [])]
    #expect(throws: RuntimeError.inventory) { try verify([stale, running]) }
    try store(stale)
    #expect(throws: RuntimeError.inventory) { try verify([peer, running]) }
    try store(peer)
    let peerBundle = ContainerResource.Bundle(path: peerPath)
    try peerBundle.write(filename: "options.json", value: options)
    try peerBundle.setContainerRootFs(fs: peerRoot)
    try peerBundle.set(configuration: stale.configuration)
    #expect(throws: RuntimeError.inventory) { try verify([peer, running]) }
    try peerBundle.set(configuration: peer.configuration)
    #expect(try verify([peer, running]) == "running")
    try Data("corrupt".utf8).write(to: path.appendingPathComponent("rootfs.json"))
    #expect(throws: (any Error).self) { try verify([peer, running]) }
}

@Test func runRequiresPinnedLocalGeneration() throws {
    let manifest = Descriptor(mediaType: "application/vnd.oci.image.manifest.v1+json", digest: generation.identity.manifest,
                              size: 123, platform: arm)
    func verify(_ pin: Generation = generation, _ local: ImageDescription = image, _ manifests: [Descriptor] = [manifest],
                config: ImageConfig = startup, layers: [String] = generation.identity.layers) throws {
        let metadata = Image(architecture: "arm64", os: "linux", config: config, rootfs: Rootfs(type: "layers", diffIDs: layers))
        try pin.verify(local, manifests: manifests, metadata: metadata)
    }
    try verify()
    try verify(generation, ImageDescription(reference: generation.stage, descriptor: image.descriptor))
    let other = Generation(stage: "sbx/ubuntu:" + String(repeating: "e", count: 32), identity: generation.identity)
    #expect(throws: RuntimeError.generation) { try verify(other) }
    var implicit = manifest
    implicit.platform = Platform(arch: "arm64", os: "linux")
    try verify(generation, image, [implicit])
    for stage in ["sbx/ubuntu:latest", "sbx/sbx-trust:" + String(repeating: "b", count: 32)] {
        let invalid = Generation(stage: stage, identity: generation.identity)
        #expect(throws: RuntimeError.self) { try verify(invalid, ImageDescription(reference: stage, descriptor: image.descriptor)) }
    }
    let wrongDigest = Descriptor(mediaType: manifest.mediaType, digest: generation.identity.index, size: 123, platform: arm)
    #expect(throws: RuntimeError.self) { try verify(generation, image, [wrongDigest]) }
    var changed = manifest
    changed.platform = Platform(arch: "amd64", os: "linux")
    #expect(throws: RuntimeError.self) { try verify(generation, image, [changed]) }
    #expect(throws: RuntimeError.self) { try verify(generation, image, [manifest, manifest]) }
    #expect(throws: RuntimeError.self) { try verify(generation, ImageDescription(reference: image.reference, descriptor: changed)) }
    #expect(throws: RuntimeError.self) { try verify(layers: []) }
    #expect(throws: RuntimeError.self) { try verify(config: ImageConfig(user: "root", env: startup.env, cmd: startup.cmd)) }
}

@Test func checkedImagesRequireAgreementAndEveryPinnedLayer() throws {
    let tool = Generation(stage: "sbx/tool:" + String(repeating: "a", count: 32), identity: generation.identity)
    let trust = Generation(stage: "sbx/sbx-trust:" + run.token + "-" + String(repeating: "b", count: 32),
                           identity: generation.identity)
    func row(_ pin: Generation, digest: String = generation.identity.index, platform: Platform = arm,
             manifest: String = generation.identity.manifest, layers: [String] = generation.identity.layers,
             config: ImageConfig = startup, copies: Int = 1) -> ImageResource {
        let descriptor = Descriptor(mediaType: image.descriptor.mediaType, digest: digest, size: 321)
        let description = ImageDescription(reference: "docker.io/" + pin.stage, descriptor: descriptor)
        let metadata = Image(architecture: "arm64", os: "linux", config: config, rootfs: Rootfs(type: "layers", diffIDs: layers))
        let variant = ImageResource.Variant(platform: platform, digest: manifest, size: 42, config: metadata)
        return ImageResource(configuration: .init(description: description, creationDate: Date(timeIntervalSince1970: 0)),
                             variants: Array(repeating: variant, count: copies))
    }
    let images = [row(generation), row(tool), row(trust)]
    let pins = [generation, tool, trust]
    let result = try checkedImages(pins, inspected: images, listed: images.reversed())
    #expect(Set(result.keys) == Set(pins.map(\.stage)))
    _ = try checkedImages([generation, generation], inspected: [row(generation)], listed: images)
    let latest = Generation(stage: "sbx/tool:latest", identity: generation.identity)
    #expect(throws: RuntimeError.self) { try checkedImages([latest], inspected: [row(latest)], listed: [row(latest)]) }
    for changed in [row(tool, digest: generation.identity.manifest), row(tool, manifest: generation.identity.index),
                    row(tool, layers: []), row(tool, layers: [generation.identity.index]), row(tool, copies: 2),
                    row(tool, platform: Platform(arch: "amd64", os: "linux")),
                    row(tool, config: ImageConfig(user: "root", env: startup.env, cmd: startup.cmd)),
                    row(tool, config: ImageConfig(user: "sandbox", env: startup.env, cmd: ["changed"]))] {
        #expect(throws: RuntimeError.generation) { try checkedImages([tool], inspected: [changed], listed: [changed]) }
    }
    let environment = try #require(startup.env)
    let drift = row(tool, config: ImageConfig(user: "sandbox", env: environment + ["LANGUAGE=en"], cmd: startup.cmd))
    for listing in [[], [row(tool), row(tool)], [row(generation)], [drift]] {
        #expect(throws: RuntimeError.generation) { try checkedImages([tool], inspected: [row(tool)], listed: listing) }
        #expect(throws: RuntimeError.generation) { try checkedImages([tool], inspected: listing, listed: [row(tool)]) }
    }
}

@Test func runPreservesLaunchAndMountContract() throws {
    let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    let workspace = root.appendingPathComponent("project,=:name")
    try FileManager.default.createDirectory(at: workspace, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: root) }
    try FileManager.default.createDirectory(at: root.appendingPathComponent(".sbx/state"), withIntermediateDirectories: true,
                                            attributes: [.posixPermissions: 0o700])
    let disk = try Disk(home: root.path, sandbox: "sbx-p-" + String(repeating: "a", count: 32))
    let file = root.appendingPathComponent("my notes")
    try Data().write(to: file)
    let folder = root.appendingPathComponent("reference")
    try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: false)
    for writable in [true, false] {
        let launch = Launch(workspace: workspace.path, mounts: [
            .init(source: folder.path, destination: "/mnt/data", kind: .directory, writable: writable),
            .init(source: file.path, destination: "/home/sandbox/note", kind: .file, writable: !writable),
        ], ssh: writable)
        let (config, _) = try launch.creation(run: run, disk: disk, image: image, system: .init())
        #expect(config.id == run.id)
        #expect(config.image.digest == generation.identity.index)
        #expect(config.labels == ["sbx.project": run.project, "sbx.instance": run.token])
        #expect(config.platform.os == "linux" && config.platform.architecture == "arm64")
        #expect(config.networks.isEmpty && config.publishedPorts.isEmpty && config.publishedSockets.isEmpty)
        #expect(config.dns?.nameservers == ["192.168.127.1"])
        #expect(config.capAdd == ["CAP_NET_ADMIN"] && config.capDrop.isEmpty)
        #expect(config.useInit && !config.readOnly && config.ssh == writable)
        #expect(config.readonlyPaths?.contains("/workspace/.sbx") == true)
        #expect(config.initProcess.user.description == "sandbox")
        #expect(config.initProcess.workingDirectory == "/workspace" && !config.initProcess.terminal)
        #expect(config.initProcess.executable == "/usr/bin/sleep" && config.initProcess.arguments == ["infinity"])
        #expect(config.initProcess.environment == ["HOME=/home/sandbox", "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"])
        #expect(config.mounts.dropLast().allSatisfy { $0.type == .virtiofs })
        #expect(config.mounts.last?.isBlock == true)
        #expect(config.mounts.map(\.destination) == ["/home/sandbox/note", "/workspace", "/mnt/data", "/run/sbx-data"])
        #expect(config.mounts.map(\.source) == [file.path, workspace.path, folder.path, disk.path])
        #expect(config.mounts.map(\.options) == [writable ? ["ro"] : [], [], writable ? [] : ["ro"], []])
        var vm = ContainerSnapshot(configuration: config, status: .running, networks: [])
        try launch.verify(run: run, listed: vm, inspected: vm)
        vm.configuration.mounts.swapAt(0, 2)
        #expect(throws: RuntimeError.inventory) { try launch.verify(run: run, listed: vm, inspected: vm) }
    }
    let unsafe = Launch(workspace: workspace.path, mounts: [
        .init(source: folder.path, destination: "/workspace/.sbx", kind: .directory, writable: true),
    ], ssh: false)
    #expect(throws: RuntimeError.launch) {
        try unsafe.creation(run: run, disk: disk, image: image, system: .init())
    }
}
