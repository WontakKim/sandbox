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

@Test(arguments: ["prepare", "release"])
func guestRejectsDriftAndCancellationBeforeInvocation(action: String) async throws {
    let run = Run(id: id, token: String(repeating: "b", count: 64), project: String(repeating: "c", count: 64))
    var request: [String: Any] = ["action": action, "generation": String(id.dropFirst(6)), "container": operation,
                                  "process": String(repeating: "d", count: 32)]
    if action == "prepare" {
        request["args"] = ["true"]
        request["env"] = [String: String]()
    }
    let guest = try GuestOperation(action: action, run: run, operation: operation, request: request)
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
