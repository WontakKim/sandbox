import ContainerAPIClient
import Containerization
import ContainerizationOCI
import Foundation
import NIOPosix

protocol GuestAgent: Sendable {
    func createProcess(id: String, containerID: String?, stdinPort: UInt32?, stdoutPort: UInt32?, stderrPort: UInt32?,
                       ociRuntimePath: String?, configuration: Spec, options: Data?) async throws
    func startProcess(id: String, containerID: String?) async throws -> Int32
    func waitProcess(id: String, containerID: String?, timeoutInSeconds: Int64?) async throws -> Containerization.ExitStatus
    func signalProcess(id: String, containerID: String?, signal: Int32) async throws
    func deleteProcess(id: String, containerID: String?) async throws
    func close() async throws
}

extension Vminitd: GuestAgent {}

extension Run {
    func connect(_ client: ContainerClient) async throws -> Vminitd {
        let connection = try await client.dial(id: id, port: Vminitd.port)
        return try await Vminitd(connection: connection, group: MultiThreadedEventLoopGroup.singleton)
    }

    func invoke(operation: String, state: String, connect: @Sendable () async throws -> any GuestAgent) async throws {
        guard state == "running" else { throw RuntimeError.inventory }
        let tools = "/run/container/\(id)/rootfs/opt/sbx"
        var process = ContainerizationOCI.Process(args: [tools + "/sbx-guest", "invoke", id, operation],
                                                   env: ["PATH=\(tools):/usr/local/bin:/usr/bin:/bin", "TMPDIR=/tmp"])
        process.user = User(uid: 0, gid: 0)
        process.capabilities = Containerization.LinuxCapabilities.allCapabilities.toOCI()
        // Vminitd reserves a VM-root process ID for the lifetime of the VM, even after deletion.
        let processID = "sbx-" + UUID().uuidString.lowercased()
        let agent = try await connect()
        do {
            try await agent.createProcess(id: processID, containerID: nil, stdinPort: nil, stdoutPort: nil, stderrPort: nil,
                                          ociRuntimePath: nil, configuration: Spec(process: process), options: nil)
            let status: Containerization.ExitStatus
            do {
                _ = try await agent.startProcess(id: processID, containerID: nil)
                status = try await agent.waitProcess(id: processID, containerID: nil, timeoutInSeconds: 120)
            } catch {
                // Deletion alone drops bookkeeping without stopping a live root process.
                try await agent.signalProcess(id: processID, containerID: nil, signal: SIGKILL)
                try await agent.deleteProcess(id: processID, containerID: nil)
                throw error
            }
            try await agent.deleteProcess(id: processID, containerID: nil)
            guard status.exitCode == 0 else { throw RuntimeError.invoke }
        } catch {
            try await agent.close()
            throw error
        }
        try await agent.close()
    }
}
