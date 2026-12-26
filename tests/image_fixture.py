def image(reference, number=1):
    # Apple Container 1.8 returns an OCI index and a separate manifest per platform.
    index = f"{number:064x}"
    platform = {"architecture": "arm64", "os": "linux"}
    return {
        "configuration": {"name": "docker.io/" + reference, "descriptor": {"digest": "sha256:" + index}},
        "id": index,
        "variants": [{
            "platform": platform,
            "digest": f"sha256:{number + 100:064x}",
            "config": {
                **platform,
                "rootfs": {"type": "layers", "diff_ids": ["sha256:" + "a" * 64, f"sha256:{number + 200:064x}"]},
                "config": {"User": "sandbox", "Env": ["PATH=/usr/bin", "HOME=/home/sandbox"], "Cmd": ["/bin/bash"]},
            },
        }],
    }
