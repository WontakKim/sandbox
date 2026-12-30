import ContainerAPIClient
import ContainerResource
import Foundation

extension FileHandle {
    func readLimited(_ limit: Int, framed: Bool = false) throws -> Data {
        var result = Data()
        var buffer = [UInt8](repeating: 0, count: min(65536, limit + 1))
        while true {
            // Foundation may wait for the full read size on a socket that stays open for permission.
            let count = Darwin.read(fileDescriptor, &buffer, min(buffer.count, limit + 1 - result.count))
            if count < 0 && errno == EINTR { continue }
            guard count >= 0 else { throw RuntimeError.request }
            if count == 0 { break }
            let chunk = buffer.prefix(count)
            if framed, let newline = chunk.firstIndex(of: 10) {
                guard newline == chunk.endIndex - 1 else { throw RuntimeError.request }
                result.append(contentsOf: chunk.dropLast())
                return result
            }
            result.append(contentsOf: chunk)
            guard result.count <= limit else { throw RuntimeError.request }
        }
        guard !framed else { throw RuntimeError.request }
        return result
    }
}

struct GuestOperation {
    let operation: String
    private let action: String
    private let payload: Data?

    init(action: String, run: Run, operation: String, request: [String: Any]?) throws {
        guard operation.wholeMatch(of: /[0-9a-f]{32}/) != nil else { throw RuntimeError.request }
        self.operation = operation
        self.action = action
        let generation = String(run.id.dropFirst(6))
        switch action {
        case "observe", "ack":
            guard request == nil else { throw RuntimeError.request }
            payload = nil
        case "inventory":
            guard request == nil else { throw RuntimeError.request }
            payload = try JSONEncoder().encode(["action": action, "generation": generation])
        case "prepare", "release":
            guard let request, request["action"] as? String == action, request["generation"] as? String == generation,
                  let container = request["container"] as? String, container.wholeMatch(of: /[0-9a-f]{32}/) != nil,
                  let process = request["process"] as? String, process.wholeMatch(of: /[0-9a-f]{32}/) != nil,
                  process != container else { throw RuntimeError.request }
            var keys: Set<String> = ["action", "generation", "container", "process"]
            if action == "prepare" {
                keys.formUnion(["args", "env"])
                guard let args = request["args"] as? [String], args.first?.isEmpty == false,
                      !args.contains(where: { $0.contains("\0") }), let env = request["env"] as? [String: String],
                      env.allSatisfy({ key, value in
                          key.wholeMatch(of: /[A-Za-z_][A-Za-z0-9_]*/) != nil && !["HOME", "PATH", "SSH_AUTH_SOCK"].contains(key)
                              && !value.contains("\0")
                      }) else { throw RuntimeError.request }
            }
            guard Set(request.keys) == keys else { throw RuntimeError.request }
            // Re-encode the validated object; never pass an ambiguous JSON stream to a second decoder.
            let bytes = try JSONSerialization.data(withJSONObject: request, options: [.withoutEscapingSlashes])
            guard bytes.count <= 1 << 20 else { throw RuntimeError.request }
            payload = bytes
        default:
            throw RuntimeError.request
        }
    }

    nonisolated(nonsending) func perform(
        verify: () async throws -> Void, transfer: (GuestTransfer) async throws -> Data,
        authorize: () throws -> Void, invoke: () async throws -> Void
    ) async throws -> Data {
        try await verify()
        if let payload {
            _ = try await transfer(.stage(payload))
            try await verify()
            if action != "inventory" {
                try authorize()
                try await verify()
            }
            try await invoke()
            try await verify()
        }
        let result: Data
        if action == "ack" {
            _ = try await transfer(.ack)
            result = try JSONEncoder().encode(["state": "acknowledged"])
        } else {
            result = try await transfer(action == "inventory" ? .consume : .read)
            guard !result.isEmpty else { throw RuntimeError.invoke }
        }
        try await verify()
        return result
    }
}

enum GuestTransfer {
    case stage(Data), read, consume, ack

    func configuration(operation: String) -> ProcessConfiguration {
        var script = #"""
        [ "$(readlink -e /opt/sbx)" = /opt/sbx ]
        [ "$(stat -c %u:%g:%a /opt/sbx)" = 0:0:700 ]

        """#
        var count = 0
        switch self {
        case .stage(let payload):
            count = payload.count
            script += #"""
            [ ! -e "$1.reply" ] && [ ! -L "$1.reply" ] || exit 1
            [ ! -e "$1.json" ] && [ ! -L "$1.json" ] || exit 1
            umask 077
            set -C
            head -c "$2" > "$1.json"
            [ "$(stat -c %u:%g:%a:%h:%s "$1.json")" = "0:0:600:1:$2" ]
            """#
        case .read, .consume, .ack:
            if case .ack = self { script += "[ -e \"$1.reply\" ] || [ -L \"$1.reply\" ] || exit 0\n" }
            script += #"""
            [ -f "$1.reply" ] && [ ! -L "$1.reply" ] || exit 1
            [ "$(stat -c %u:%g:%a:%h "$1.reply")" = 0:0:600:1 ]

            """#
            if case .ack = self {
                script += "rm -- \"$1.reply\""
            } else {
                script += "[ \"$(stat -c %s \"$1.reply\")\" -le 4194304 ]\nhead -c 4194305 \"$1.reply\""
                if case .consume = self { script += "\nrm -- \"$1.reply\"" }
            }
        }
        return ProcessConfiguration(executable: "/bin/sh", arguments: ["-ceu", script, "sh", "/opt/sbx/" + operation, String(count)],
                                    environment: ["PATH=/usr/bin:/bin"])
    }

    func execute(_ client: ContainerClient, run: Run, operation: String) async throws -> Data {
        let input: Pipe?
        let output: Pipe?
        switch self {
        case .stage: input = Pipe(); output = nil
        case .read, .consume: input = nil; output = Pipe()
        case .ack: input = nil; output = nil
        }
        let process = try await client.createProcess(containerId: run.id, processId: UUID().uuidString.lowercased(),
            configuration: configuration(operation: operation), stdio: [input?.fileHandleForReading, output?.fileHandleForWriting, nil])
        try input?.fileHandleForReading.close()
        try output?.fileHandleForWriting.close()
        do {
            try await process.start()
            if case .stage(let payload) = self {
                try input?.fileHandleForWriting.write(contentsOf: payload)
                try input?.fileHandleForWriting.close()
            }
            let drain = Task.detached {
                guard let reader = output?.fileHandleForReading else { return Data() }
                defer { reader.closeFile() }
                return try reader.readLimited(4 << 20)
            }
            guard try await process.wait() == 0 else { throw RuntimeError.invoke }
            return try await drain.value
        } catch {
            try? await process.kill(SIGKILL)
            throw error
        }
    }
}
