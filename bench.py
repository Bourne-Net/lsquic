#!/usr/bin/env python3
"""Run Bourne-backed lsquic http_server and benchmark from the client in ip.yaml."""

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
WORKSPACE = ROOT.parent.parent
SIZES = ("4K", "32K", "256K", "2048K")
HTTP_PORT = 4433
SNI_HOST = "localhost"


def die(msg):
    print(f"bench: {msg}", file=sys.stderr)
    sys.exit(1)


def run(argv, **kwargs):
    return subprocess.run(argv, check=True, universal_newlines=True, **kwargs)


def capture(argv, **kwargs):
    return subprocess.check_output(argv, universal_newlines=True, **kwargs)


def load_yaml(path):
    try:
        import yaml
    except ImportError:
        die("PyYAML is required to read ip.yaml / config.yaml")
    data = yaml.safe_load(path.read_text()) or {}
    if not isinstance(data, dict):
        die(f"invalid yaml: {path}")
    return data


def parse_cpu_list(text):
    cpus = []
    for part in text.strip().split(","):
        if not part:
            continue
        if "-" in part:
            start, end = part.split("-", 1)
            cpus.extend(range(int(start), int(end) + 1))
        else:
            cpus.append(int(part))
    return cpus


def cpu_numa(cpu):
    node_root = Path("/sys/devices/system/node")
    for node in sorted(node_root.glob("node[0-9]*")):
        if cpu in parse_cpu_list((node / "cpulist").read_text()):
            return int(node.name[4:])
    return 0


def nic_numa(iface):
    pci = Path(f"/sys/class/net/{iface}/device/numa_node")
    if pci.exists():
        value = int(pci.read_text().strip())
        if value >= 0:
            return value
    irqs = queue0_irqs(iface)
    if irqs:
        affinity = Path(f"/proc/irq/{irqs[0]}/smp_affinity_list").read_text()
        cpus = parse_cpu_list(affinity)
        if cpus:
            return cpu_numa(cpus[0])
    return 0


def physical_cpus(node):
    cpulist = Path(f"/sys/devices/system/node/node{node}/cpulist").read_text()
    chosen = []
    seen_siblings = set()
    for cpu in parse_cpu_list(cpulist):
        if cpu in seen_siblings:
            continue
        siblings_path = Path(
            f"/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list"
        )
        siblings = parse_cpu_list(siblings_path.read_text()) if siblings_path.exists() else [cpu]
        seen_siblings.update(siblings)
        chosen.append(cpu)
    return chosen


def current_combined(iface):
    text = capture(["ethtool", "-l", iface])
    combined = None
    in_current = False
    for line in text.splitlines():
        if line.startswith("Current hardware settings"):
            in_current = True
            continue
        if in_current and line.strip().startswith("Combined:"):
            combined = int(line.split(":", 1)[1].strip())
    if combined is None:
        die(f"cannot read combined queues for {iface}")
    return combined


def nic_irqs(iface):
    device = Path(f"/sys/class/net/{iface}/device").resolve().name
    rows = []
    for line in Path("/proc/interrupts").read_text().splitlines():
        if ":" not in line:
            continue
        irq_s, rest = line.split(":", 1)
        irq_s = irq_s.strip()
        if not irq_s.isdigit():
            continue
        name = rest.split()[-1]
        if (
            name.startswith(f"{device}-")
            or name.startswith(f"{iface}-")
            or name.startswith(f"i40e-{iface}-")
            or name.startswith("mlx5_comp")
            and device in name
        ):
            rows.append((int(irq_s), name))
    return rows


def queue0_irqs(iface):
    device = Path(f"/sys/class/net/{iface}/device").resolve().name
    wanted = {
        f"{device}-input.0",
        f"{device}-output.0",
        f"{iface}-TxRx-0",
        f"{iface}-rx-0",
        f"{iface}-tx-0",
        f"{iface}-0",
        f"i40e-{iface}-TxRx-0",
        f"mlx5_comp0@pci:{device}",
    }
    return [irq for irq, name in nic_irqs(iface) if name in wanted]


def save_irq_affinity(iface):
    saved = {}
    for irq, _name in nic_irqs(iface):
        path = Path(f"/proc/irq/{irq}/smp_affinity_list")
        if path.exists():
            saved[str(irq)] = path.read_text().strip()
    return saved


def restore_irq_affinity(saved):
    for irq, affinity in saved.items():
        path = Path(f"/proc/irq/{irq}/smp_affinity_list")
        if path.exists():
            path.write_text(affinity)


def wait_carrier(iface, timeout=8.0):
    carrier = Path(f"/sys/class/net/{iface}/carrier")
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if carrier.read_text().strip() == "1":
                return
        except OSError:
            pass
        time.sleep(0.1)


def load_bourne(iface, sidecar_cpu):
    ko = WORKSPACE / "Bourne" / "build" / "kernel" / f"bourne_{os.uname().release}.ko"
    if Path("/sys/module/bourne").exists():
        run(["rmmod", "bourne"])
    if not ko.exists():
        die(f"missing {ko}; run ./compile.sh first")
    run(["insmod", str(ko), f"tx_cpus={sidecar_cpu}", "pool_queues=1"])


def wait_listen(port, timeout=8.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        sockets = capture(["ss", "-uln"])
        if f":{port} " in sockets or sockets.rstrip().endswith(f":{port}"):
            return
        time.sleep(0.1)
    die(f"http_server did not listen on UDP {port}")


def ssh_base(client_ip, client_port):
    cmd = []
    sudo_user = os.environ.get("SUDO_USER")
    if os.geteuid() == 0 and sudo_user:
        cmd.extend(["sudo", "-u", sudo_user, "-H"])
    cmd.extend([
        "ssh",
        "-p",
        str(client_port),
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=accept-new",
        client_ip,
    ])
    return cmd


def irqbalance_active():
    try:
        out = capture(["systemctl", "is-active", "irqbalance"])
        return out.strip() == "active"
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        return False


def run_oha(ssh_cmd, remote, timeout):
    proc = subprocess.run(
        ssh_cmd + [remote],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr)
        die(f"oha failed with status {proc.returncode}")
    try:
        return json.loads(proc.stdout)
    except ValueError:
        sys.stderr.write(proc.stdout)
        sys.stderr.write(proc.stderr)
        die("oha did not return JSON")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=10)
    parser.add_argument("--connections", type=int, default=50)
    parser.add_argument("--port", type=int, default=HTTP_PORT)
    args = parser.parse_args()

    if os.geteuid() != 0:
        die("run as root so queues, IRQs, and bourne.ko can be configured")

    ip_cfg = load_yaml(WORKSPACE / "ip.yaml")
    host_cfg = load_yaml(WORKSPACE / "config.yaml")
    iface = str(host_cfg.get("nic") or "eth1")
    server_ip = str(ip_cfg["server_ip"])
    client_ip = str(ip_cfg["client_ip"])
    client_port = int(ip_cfg["client_port"])

    binary = ROOT / "build" / "lsquic" / "bin" / "http_server"
    cert = ROOT / "certs" / "cert.pem"
    key = ROOT / "certs" / "key.pem"
    www = ROOT / "www"
    if not binary.exists():
        die(f"missing {binary}; run ./compile.sh first")
    for size in SIZES:
        if not (www / size).exists():
            die(f"missing payload {www / size}; run ./compile.sh first")

    orig_combined = current_combined(iface)
    orig_affinity = save_irq_affinity(iface)
    orig_irqbalance = irqbalance_active()
    server_proc = None
    log_file = None
    results = []

    def restore():
        nonlocal server_proc, log_file
        if server_proc and server_proc.poll() is None:
            server_proc.send_signal(signal.SIGTERM)
            try:
                server_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server_proc.kill()
                server_proc.wait()
        if log_file:
            log_file.close()
            log_file = None
        try:
            if current_combined(iface) != orig_combined:
                run(["ethtool", "-L", iface, "combined", str(orig_combined)])
                wait_carrier(iface)
        except Exception as exc:  # noqa: BLE001
            print(f"bench: restore combined queues failed: {exc}", file=sys.stderr)
        try:
            restore_irq_affinity(orig_affinity)
        except Exception as exc:  # noqa: BLE001
            print(f"bench: restore IRQ affinity failed: {exc}", file=sys.stderr)
        if orig_irqbalance:
            try:
                run(["systemctl", "start", "irqbalance"])
            except Exception as exc:  # noqa: BLE001
                print(f"bench: restore irqbalance failed: {exc}", file=sys.stderr)

    def on_signal(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)

    try:
        if orig_irqbalance:
            run(["systemctl", "stop", "irqbalance"])

        if orig_combined != 1:
            run(["ethtool", "-L", iface, "combined", "1"])
            wait_carrier(iface)

        node = nic_numa(iface)
        cpus = physical_cpus(node)
        if len(cpus) < 3:
            die(f"need at least 3 physical CPUs on NUMA node {node}")
        irq_cpu, server_cpu, sidecar_cpu = cpus[0], cpus[1], cpus[2]
        print(
            f"bench: iface={iface} numa={node} irq_cpu={irq_cpu} "
            f"server_cpu={server_cpu} sidecar_cpu={sidecar_cpu}"
        )

        irqs = queue0_irqs(iface)
        if not irqs:
            die(f"no queue 0 IRQs found for {iface}")
        for irq in irqs:
            Path(f"/proc/irq/{irq}/smp_affinity_list").write_text(str(irq_cpu))

        load_bourne(iface, sidecar_cpu)

        log_path = ROOT / "build" / "http_server.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_file = open(log_path, "w", encoding="utf-8")
        env = os.environ.copy()
        env["BOURNE_IFACE"] = iface
        server_proc = subprocess.Popen(
            [
                "taskset",
                "-c",
                str(server_cpu),
                str(binary),
                "-c",
                f"{SNI_HOST},{cert},{key}",
                "-s",
                f"{server_ip}:{args.port}",
                "-r",
                str(www),
                "-L",
                "error",
            ],
            stdout=log_file,
            stderr=subprocess.STDOUT,
            env=env,
        )
        time.sleep(0.3)
        if server_proc.poll() is not None:
            die(f"http_server exited early; see {log_path}")
        wait_listen(args.port)

        ssh_cmd = ssh_base(client_ip, client_port)
        worker_threads = max(4, min(args.connections, 16))
        for size in SIZES:
            url = f"https://{SNI_HOST}:{args.port}/{size}"
            remote = (
                "ulimit -n \"$(ulimit -Hn)\"; "
                "oha --http-version=3 --insecure --no-tui --output-format json "
                f"--worker-threads {worker_threads} "
                f"--connect-to {SNI_HOST}:{args.port}:{server_ip}:{args.port} "
                f"-c {args.connections} -z {args.seconds}s {url}"
            )
            print(f"bench: {size} https://{server_ip}:{args.port}/{size}")
            payload = run_oha(ssh_cmd, remote, timeout=args.seconds + 40)
            summary = payload.get("summary") or {}
            row = {
                "size": size,
                "rps": summary.get("requestsPerSec"),
                "successRate": summary.get("successRate"),
                "total": summary.get("total"),
                "throughputBytesPerSec": summary.get("sizePerSec"),
                "status": payload.get("statusCodeDistribution"),
                "errors": payload.get("errorDistribution"),
            }
            results.append(row)
            print(json.dumps(row, indent=2))
            success = row["successRate"]
            if success is None or success < 0.99:
                die(f"{size} successRate={success}; see client oha errors")

        out = ROOT / "bench-results.json"
        out.write_text(json.dumps(results, indent=2) + "\n")
        print(f"bench: wrote {out}")
    finally:
        restore()


if __name__ == "__main__":
    main()
