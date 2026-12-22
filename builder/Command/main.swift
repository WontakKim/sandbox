import Foundation
import SandboxBuilder

do {
    try await runBuilder(CommandLine.arguments)
} catch {
    FileHandle.standardError.write(Data("sbx-builder: \(error)\n".utf8))
    exit(1)
}
