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
