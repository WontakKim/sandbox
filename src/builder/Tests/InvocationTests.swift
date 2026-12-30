import Containerization
import ContainerizationOCI
import Foundation
import Testing
@testable import SandboxRuntime

private let id = "sbx-r-" + String(repeating: "1", count: 32)
private let operation = String(repeating: "e", count: 32)

private actor RecordingAgent: GuestAgent {
    let status: Int32?
    var calls: [String] = []
    var processID: String?

    init(status: Int32?) { self.status = status }

    func createProcess(id processID: String, containerID: String?, stdinPort: UInt32?, stdoutPort: UInt32?,
                       stderrPort: UInt32?, ociRuntimePath: String?, configuration: Spec, options: Data?) throws {
        calls.append("create")
        self.processID = processID
        #expect(containerID == nil && stdinPort == nil && stdoutPort == nil && stderrPort == nil)
        #expect(ociRuntimePath == nil && options == nil)
        let process = try #require(configuration.process)
        let tools = "/run/container/\(id)/rootfs/opt/sbx"
        #expect(process.args == [tools + "/sbx-guest", "invoke", id, operation])
        #expect(process.env == ["PATH=\(tools):/usr/local/bin:/usr/bin:/bin", "TMPDIR=/tmp"])
        #expect(process.user.uid == 0 && process.user.gid == 0 && !process.terminal)
        #expect(process.capabilities?.effective?.contains("CAP_SYS_ADMIN") == true)
    }

    func startProcess(id: String, containerID: String?) -> Int32 {
        #expect(id == processID && containerID == nil)
        calls.append("start")
        return 391
    }

    func waitProcess(id: String, containerID: String?, timeoutInSeconds: Int64?) throws -> Containerization.ExitStatus {
        #expect(id == processID && containerID == nil && timeoutInSeconds == 120)
        calls.append("wait")
        guard let status else { throw POSIXError(.ETIMEDOUT) }
        return .init(exitCode: status)
    }

    func signalProcess(id: String, containerID: String?, signal: Int32) {
        #expect(id == processID && containerID == nil && signal == SIGKILL)
        calls.append("kill")
    }

    func deleteProcess(id: String, containerID: String?) {
        #expect(id == processID && containerID == nil)
        calls.append("delete")
    }

    func close() { calls.append("close") }
}

@Test func workspaceInvocationRequiresRunningAndCleansUpTheExactProcess() async throws {
    let run = Run(id: id, token: String(repeating: "b", count: 64), project: String(repeating: "c", count: 64))
    for state in ["stopped", "absent"] {
        await #expect(throws: RuntimeError.inventory) {
            try await run.invoke(operation: operation, state: state) {
                Issue.record("Dialed a VM without verified running ownership")
                return RecordingAgent(status: 0)
            }
        }
    }
    for status: Int32? in [0, 7, nil] {
        let agent = RecordingAgent(status: status)
        if status == 0 {
            try await run.invoke(operation: operation, state: "running") { agent }
        } else {
            await #expect(throws: (any Error).self) {
                try await run.invoke(operation: operation, state: "running") { agent }
            }
        }
        let expected = ["create", "start", "wait"] + (status == nil ? ["kill"] : []) + ["delete", "close"]
        #expect(await agent.calls == expected)
    }
}

@Test func guestOperationsStageBeforePermissionAndConsumeOnlyInventory() async throws {
    let run = Run(id: id, token: String(repeating: "b", count: 64), project: String(repeating: "c", count: 64))
    let receipt = Data(#"{"state":"prepared"}"#.utf8)
    for action in ["inventory", "prepare", "release", "observe", "ack"] {
        var request: [String: Any] = ["action": action, "generation": String(id.dropFirst(6))]
        let process = action == "prepare" || action == "release"
        if process {
            request["container"] = String(repeating: "3", count: 32)
            request["process"] = String(repeating: "4", count: 32)
        }
        if action == "prepare" {
            request["args"] = ["/bin/bash", "private argument", ""]
            request["env"] = ["CARRIER": "private value"]
        }
        let guest = try GuestOperation(action: action, run: run, operation: operation, request: process ? request : nil)
        var events = [String]()
        let reply = try await guest.perform(verify: {}, transfer: { transfer in
            let config = transfer.configuration(operation: operation)
            #expect(config.user == .id(uid: 0, gid: 0))
            #expect(!config.arguments.joined().contains("private"))
            #expect(!config.environment.joined().contains("private"))
            switch transfer {
            case .stage(let payload):
                events.append("stage")
                let body = try JSONSerialization.jsonObject(with: payload) as? NSDictionary
                #expect(body == request as NSDictionary)
            case .read: events.append("read")
            case .consume: events.append("consume")
            case .ack: events.append("ack")
            }
            return receipt
        }, authorize: { events.append("permit") }, invoke: { events.append("invoke") })
        switch action {
        case "inventory": #expect(events == ["stage", "invoke", "consume"])
        case "observe": #expect(events == ["read"])
        case "ack": #expect(events == ["ack"])
        default: #expect(events == ["stage", "permit", "invoke", "read"])
        }
        if action != "ack" { #expect(reply == receipt) }
    }
}

private func mutationRequest(_ action: String) -> [String: Any] {
    var request: [String: Any] = ["action": action, "generation": String(id.dropFirst(6)), "container": operation,
                                  "process": String(repeating: "d", count: 32)]
    if action == "prepare" {
        request["args"] = ["true"]
        request["env"] = [String: String]()
    }
    return request
}

private func runGuestTransfer(_ transfer: GuestTransfer, in directory: URL) throws -> Data {
    let config = transfer.configuration(operation: operation)
    try #require(config.executable == "/bin/sh")
    var arguments = config.arguments.map { $0.replacingOccurrences(of: "/opt/sbx", with: ".") }
    try #require(arguments.indices.contains(3))
    try #require(arguments[3] == "./" + operation)
    // Model a root-owned guest directory and translate GNU metadata queries to macOS stat.
    arguments[1] = #"""
    readlink() { printf '%s\n' "$2"; }
    stat() {
        format=$(printf '%s\n' "$2" | sed 's/%u:%g/0:0/;s/%a/%Lp/;s/%h/%l/;s/%s/%z/')
        /usr/bin/stat -f "$format" "$3"
    }
    \#(arguments[1])
    """#
    let input = Pipe()
    if case .stage(let payload) = transfer { try input.fileHandleForWriting.write(contentsOf: payload) }
    try input.fileHandleForWriting.close()
    let output = Pipe()
    let process = Foundation.Process()
    process.currentDirectoryURL = directory
    process.executableURL = URL(fileURLWithPath: config.executable)
    process.arguments = arguments
    process.environment = ["PATH": "/usr/bin:/bin"]
    process.standardInput = input.fileHandleForReading
    process.standardOutput = output
    try process.run()
    let result = try output.fileHandleForReading.readToEnd()
    process.waitUntilExit()
    guard process.terminationStatus == 0 else { throw RuntimeError.invoke }
    return result ?? Data()
}

@Test(arguments: ["prepare", "release"])
func nativeMutationReplySurvivesUntilAcknowledgement(action: String) async throws {
    let manager = FileManager.default
    let directory = manager.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try manager.createDirectory(at: directory, withIntermediateDirectories: false, attributes: [.posixPermissions: 0o700])
    defer { try? manager.removeItem(at: directory) }
    let path = directory.appendingPathComponent(operation + ".reply")
    let receipt = Data((action == "prepare" ? #"{"state":"prepared"}"# : #"{"state":"running","pid":42,"start":123}"#).utf8)
    let run = Run(id: id, token: String(repeating: "b", count: 64), project: String(repeating: "c", count: 64))
    func perform(_ command: String) async throws -> Data {
        let guest = try GuestOperation(action: command, run: run, operation: operation,
                                       request: command == action ? mutationRequest(action) : nil)
        return try await guest.perform(verify: {}, transfer: { try runGuestTransfer($0, in: directory) }, authorize: {}, invoke: {
            try #require(command == action)
            try receipt.write(to: path, options: .withoutOverwriting)
            try manager.setAttributes([.posixPermissions: 0o600], ofItemAtPath: path.path)
        })
    }
    #expect(try await perform(action) == receipt)
    #expect(try await perform("observe") == receipt)
    #expect(try Data(contentsOf: path) == receipt)
    _ = try await perform("ack")
    #expect(!manager.fileExists(atPath: path.path))
    await #expect(throws: RuntimeError.invoke) { try await perform("observe") }
}

@Test(arguments: ["prepare", "release"])
func guestRejectsDriftAndCancellationBeforeInvocation(action: String) async throws {
    let run = Run(id: id, token: String(repeating: "b", count: 64), project: String(repeating: "c", count: 64))
    let guest = try GuestOperation(action: action, run: run, operation: operation, request: mutationRequest(action))
    for drift in [true, false] {
        var staged = false
        var permitted = false
        do {
            _ = try await guest.perform(verify: {
                if staged && drift { throw RuntimeError.inventory }
            }, transfer: { _ in
                staged = true
                return Data()
            }, authorize: {
                permitted = true
                throw RuntimeError.request
            }, invoke: { Issue.record("Invoked without a valid grant and permission") })
            Issue.record("Unexpected success")
        } catch let error as RuntimeError {
            #expect(staged && permitted == !drift)
            #expect(error == (drift ? .inventory : .request))
        }
    }
}

@Test func guestAcceptsRequestWhileThePermissionChannelRemainsOpen() throws {
    var sockets = [Int32](repeating: -1, count: 2)
    try #require(socketpair(AF_UNIX, SOCK_STREAM, 0, &sockets) == 0)
    let host = FileHandle(fileDescriptor: sockets[0], closeOnDealloc: true)
    let helper = FileHandle(fileDescriptor: sockets[1], closeOnDealloc: true)
    var timeout = timeval(tv_sec: 1, tv_usec: 0)
    try #require(setsockopt(sockets[1], SOL_SOCKET, SO_RCVTIMEO, &timeout, socklen_t(MemoryLayout<timeval>.size)) == 0)
    try host.write(contentsOf: Data("{}\n".utf8))
    #expect(try helper.readLimited(4 << 20, framed: true) == Data("{}".utf8))
    try host.write(contentsOf: Data("invoke\n".utf8))
    try #require(shutdown(sockets[0], SHUT_WR) == 0)
    #expect(try helper.readLimited(7) == Data("invoke\n".utf8))
}

@Test func guestReadsAreBoundedAndPermissionCannotShareTheRequestFrame() throws {
    func read(_ text: String, framed: Bool) throws -> Data {
        let pipe = Pipe()
        try pipe.fileHandleForWriting.write(contentsOf: Data(text.utf8))
        try pipe.fileHandleForWriting.close()
        return try pipe.fileHandleForReading.readLimited(12, framed: framed)
    }
    #expect(try read("{}\n", framed: true) == Data("{}".utf8))
    #expect(try read("invoke\n", framed: false) == Data("invoke\n".utf8))
    #expect(throws: RuntimeError.request) { try read("{}", framed: true) }
    #expect(throws: RuntimeError.request) { try read("{}\ninvoke\n", framed: true) }
    #expect(throws: RuntimeError.request) { try read("0123456789012", framed: false) }
}
