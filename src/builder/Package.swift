// swift-tools-version: 6.2
import PackageDescription

let package = Package(
    name: "SandboxBuilder",
    platforms: [.macOS(.v15)],
    products: [
        .executable(name: "sbx-builder", targets: ["SandboxBuilderCommand"]),
        .executable(name: "sbx-runtime", targets: ["SandboxRuntime"]),
    ],
    dependencies: [
        .package(url: "https://github.com/apple/container.git", exact: "1.8.0"),
        .package(url: "https://github.com/apple/containerization.git", exact: "0.60.1"),
        .package(url: "https://github.com/apple/swift-log.git", exact: "1.14.0"),
        .package(url: "https://github.com/apple/swift-nio.git", exact: "2.101.3"),
    ],
    targets: [
        .executableTarget(name: "SandboxBuilderCommand", dependencies: ["SandboxBuilder"], path: "Command"),
        .target(name: "SandboxBuilder", dependencies: [
            .product(name: "ContainerAPIClient", package: "container"),
            .product(name: "ContainerImagesService", package: "container"),
            .product(name: "ContainerBuild", package: "container"),
            .product(name: "ContainerPersistence", package: "container"),
            .product(name: "ContainerResource", package: "container"),
            .product(name: "ContainerizationOCI", package: "containerization"),
            .product(name: "ContainerizationArchive", package: "containerization"),
            .product(name: "Logging", package: "swift-log"),
            .product(name: "NIOPosix", package: "swift-nio"),
        ], path: "Sources"),
        .executableTarget(name: "SandboxRuntime", dependencies: [
            .product(name: "ContainerAPIClient", package: "container"),
            .product(name: "ContainerPersistence", package: "container"),
            .product(name: "ContainerResource", package: "container"),
            .product(name: "ContainerizationOCI", package: "containerization"),
            .product(name: "ContainerizationEXT4", package: "containerization"),
            .product(name: "Containerization", package: "containerization"),
            .product(name: "NIOPosix", package: "swift-nio"),
        ], path: "Runtime"),
        .testTarget(name: "SandboxBuilderTests", dependencies: ["SandboxBuilder", "SandboxRuntime"], path: "Tests"),
    ]
)
