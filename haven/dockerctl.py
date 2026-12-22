"""Thin wrapper around the docker command line."""
import json
import subprocess

from .common import NETWORK, SUBNET, HavenError


def docker(*args, timeout=120, check=True):
    try:
        result = subprocess.run(["docker", *args], capture_output=True, text=True,
                                timeout=timeout, stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        raise HavenError("Docker is not installed.")
    except subprocess.TimeoutExpired:
        raise HavenError(f"docker {args[0]} did not finish within {timeout} seconds.")
    if check and result.returncode:
        detail = (result.stderr or result.stdout).strip().splitlines()[-4:]
        raise HavenError(f"docker {args[0]} failed: " + " ".join(detail))
    return result


def ensure_network():
    found = docker("network", "inspect", NETWORK, check=False)
    if found.returncode:
        docker("network", "create", "--subnet", SUBNET, NETWORK)


def pull(image):
    """Download an image and return the exact digest that arrived."""
    docker("pull", "--quiet", image, timeout=1800)
    return digest_of(image)


def digest_of(image):
    if "@" in image:
        return image
    repo = image.rsplit(":", 1)[0]
    out = docker("image", "inspect", "--format", "{{json .RepoDigests}}", image).stdout
    digests = json.loads(out) or []
    for item in digests:
        if item.split("@")[0] == repo:
            return item
    if digests:
        return digests[0]
    raise HavenError(f"Docker did not report a digest for {image}.")


def has_image(image):
    return docker("image", "inspect", image, check=False).returncode == 0


def remove_image(image):
    docker("image", "rm", image, check=False)


def compose(folder, *args, timeout=300):
    return docker("compose", "--project-directory", str(folder),
                  "-f", str(folder / "compose.yaml"), *args, timeout=timeout)


def containers():
    """Return {container name: {state, restarts}} for Haven's containers."""
    names = docker("ps", "-a", "--filter", "label=haven.managed=1",
                   "--format", "{{.Names}}").stdout.split()
    if not names:
        return {}
    # A container can vanish between the two calls, so a non-zero exit is fine.
    result = docker("inspect", "--format",
                    "{{.Name}}\t{{.State.Status}}\t{{.RestartCount}}", *names, check=False)
    found = {}
    for line in result.stdout.splitlines():
        name, status, restarts = line.split("\t")
        found[name.lstrip("/")] = {"state": status, "restarts": int(restarts)}
    return found


def logs(container, lines=300):
    result = docker("logs", "--tail", str(int(lines)), "--timestamps", container,
                    check=False, timeout=30)
    # Apps write to both streams; sort by timestamp to put them back in order.
    merged = sorted((result.stdout + result.stderr).splitlines())
    return "\n".join(merged)
