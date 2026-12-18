import csv
import os
import subprocess
import time
import yaml

from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from netmiko import ConnectHandler

PLAYBOOK = "deploy_golden.yaml"
INVENTORY_FILE = "inventory.yaml"
DESIRED_STATE_FILE = "desired_state.yaml"

MAX_WORKERS = 7
SSH_TIMEOUT = 15


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def load_yaml(filename):
    with open(filename, "r") as file:
        return yaml.safe_load(file)


def load_inventory():
    inventory = load_yaml(INVENTORY_FILE)
    global_vars = inventory.get("all", {}).get("vars", {})
    children = inventory.get("all", {}).get("children", {})

    devices = []

    for group_name, group_data in children.items():
        role = "router" if group_name == "routers" else "switch"

        for hostname, host_data in group_data.get("hosts", {}).items():
            devices.append({
                "name": hostname,
                "host": host_data.get("ansible_host"),
                "username": global_vars.get("ansible_user"),
                "password": global_vars.get("ansible_password"),
                "secret": global_vars.get("ansible_become_password"),
                "device_type": "cisco_ios",
                "role": role
            })

    return devices


def run_command(connection, command):
    return connection.send_command(command)


def check_device(device, policy):
    results = []
    name = device["name"]
    role = device["role"]
    xyz = str(policy["npm_xyz"])

    try:
        connection = ConnectHandler(
            device_type=device["device_type"],
            host=device["host"],
            username=device["username"],
            password=device["password"],
            secret=device["secret"],
            timeout=SSH_TIMEOUT
        )

        try:
            connection.enable()

            expected_hostname = f"{name}-{xyz}"
            output = run_command(
                connection,
                "show running-config | include hostname"
            )

            results.append({
                "device": name,
                "check": "HOSTNAME",
                "status": "COMPLIANT" if expected_hostname in output else "DRIFT",
                "detail": output.strip()
            })

            syslog_server = str(policy["syslog_server"])
            output = run_command(
                connection,
                "show running-config | include logging host"
            )

            results.append({
                "device": name,
                "check": "SYSLOG",
                "status": "COMPLIANT" if syslog_server in output else "DRIFT",
                "detail": output.strip()
            })

            if role == "router":
                loopback = policy["router_policy"]["loopback"]
                interface_name = loopback["name"]

                output = run_command(
                    connection,
                    f"show running-config interface {interface_name}"
                )

                ip_ok = (
                    str(loopback["ip"]) in output
                    and str(loopback["mask"]) in output
                )
                description_ok = loopback["description"] in output

                results.append({
                    "device": name,
                    "check": "LOOPBACK_IP",
                    "status": "COMPLIANT" if ip_ok else "DRIFT",
                    "detail": output.strip()
                })

                results.append({
                    "device": name,
                    "check": "LOOPBACK_DESCRIPTION",
                    "status": "COMPLIANT" if description_ok else "DRIFT",
                    "detail": output.strip()
                })

                brief = run_command(
                    connection,
                    "show ip interface brief"
                )

                interface_line = next(
                    (line for line in brief.splitlines()
                     if interface_name in line),
                    ""
                )

                parts = interface_line.split()
                interface_ok = (
                    len(parts) >= 6
                    and parts[-2].lower() == "up"
                    and parts[-1].lower() == "up"
                )

                results.append({
                    "device": name,
                    "check": "LOOPBACK_STATUS",
                    "status": "COMPLIANT" if interface_ok else "DRIFT",
                    "detail": interface_line or "Interface not found"
                })

            else:
                vlan = policy["switch_policy"]["vlan"]
                vlan_id = str(vlan["id"])
                vlan_name = str(vlan["name"])

                output = run_command(
                    connection,
                    f"show vlan id {vlan_id}"
                )

                vlan_ok = (
                    vlan_id in output
                    and vlan_name in output
                    and "active" in output.lower()
                )

                results.append({
                    "device": name,
                    "check": "GUARDIAN_VLAN",
                    "status": "COMPLIANT" if vlan_ok else "DRIFT",
                    "detail": output.strip()
                })

        finally:
            connection.disconnect()

    except Exception as error:
        results.append({
            "device": name,
            "check": "CONNECTION",
            "status": "UNREACHABLE",
            "detail": str(error)
        })

    return results


def poll_all(devices, policy):
    all_results = []

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = [
            executor.submit(check_device, device, policy)
            for device in devices
        ]

        for future in as_completed(futures):
            try:
                all_results.extend(future.result())
            except Exception as error:
                print("[POLL ERROR]", error)

    return all_results


def run_ansible(hosts):
    hosts = sorted(set(hosts))
    limit = ",".join(hosts)

    command = [
        "ansible-playbook",
        "-i", INVENTORY_FILE,
        PLAYBOOK,
        "--limit", limit
    ]

    print("[AUTO-HEAL] ansible-playbook --limit", limit)

    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=180
        )

        if result.stdout:
            print(result.stdout)

        if result.stderr:
            print(result.stderr)

        print("[AUTO-HEAL] Return code:", result.returncode)
        return result.returncode == 0

    except Exception as error:
        print("[AUTO-HEAL] FAILED:", error)
        return False


def write_csv(filename, rows):
    exists = os.path.isfile(filename)

    with open(filename, "a", newline="") as file:
        fields = [
            "timestamp", "cycle", "device",
            "check", "status", "action", "detail"
        ]

        writer = csv.DictWriter(file, fieldnames=fields)

        if not exists:
            writer.writeheader()

        writer.writerows(rows)


def write_report(filename, message):
    with open(filename, "a") as file:
        file.write(message + "\n")


def main():
    policy = load_yaml(DESIRED_STATE_FILE)
    devices = load_inventory()

    xyz = str(policy["npm_xyz"])
    poll_interval = int(policy["guardian"]["poll_interval"])
    max_attempts = int(policy["guardian"]["max_heal_attempts"])

    csv_file = f"monitoring_log_{xyz}.csv"
    report_file = f"incident_report_{xyz}.md"

    heal_attempts = {}
    incident_open = {}
    cycle = 0

    print("=" * 60)
    print("NETWORK GUARDIAN - SELF HEALING SYSTEM")
    print("NPM:", xyz)
    print("Devices:", len(devices))
    print("Polling interval:", poll_interval, "seconds")
    print("Maximum heal attempts:", max_attempts)
    print("=" * 60)

    write_report(
        report_file,
        f"\n## Guardian started: {now()}"
    )

    while True:
        cycle += 1
        timestamp = now()
        start = time.time()

        print(f"\n===== CYCLE {cycle} | {timestamp} =====")

        results = poll_all(devices, policy)

        drifted = set()
        unreachable = set()

        for result in results:
            if result["status"] == "DRIFT":
                drifted.add(result["device"])
            elif result["status"] == "UNREACHABLE":
                unreachable.add(result["device"])

        for device in devices:
            name = device["name"]

            if name in unreachable:
                print(f"[UNREACHABLE] {name}")
            elif name in drifted:
                failed = [
                    item["check"] for item in results
                    if item["device"] == name
                    and item["status"] == "DRIFT"
                ]
                print(f"[DRIFT] {name}: {', '.join(failed)}")
            else:
                print(f"[OK] {name}")

        # Open new incidents
        for name in drifted:
            if name not in incident_open:
                incident_open[name] = time.time()
                heal_attempts[name] = 0

                write_report(
                    report_file,
                    f"\n### INCIDENT OPENED: {name}\n"
                    f"- Time: {timestamp}\n"
                    "- Status: DRIFT"
                )

        # Detect recovered devices
        recovered = (
            set(incident_open.keys())
            - drifted
            - unreachable
        )

        for name in sorted(recovered):
            duration = time.time() - incident_open[name]
            attempts = heal_attempts.get(name, 0)

            print(
                f"[RECOVERED] {name} | "
                f"Time to recover: {duration:.2f} seconds | "
                f"Attempts: {attempts}"
            )

            write_report(
                report_file,
                f"\n### INCIDENT RECOVERED: {name}\n"
                f"- Time: {timestamp}\n"
                f"- Time to recover: {duration:.2f} seconds\n"
                f"- Healing attempts: {attempts}\n"
                "- Status: VERIFIED_RECOVERED"
            )

            del incident_open[name]
            heal_attempts.pop(name, None)

        # Select devices for healing
        hosts_to_heal = []

        for name in sorted(drifted):
            attempts = heal_attempts.get(name, 0)

            if attempts < max_attempts:
                heal_attempts[name] = attempts + 1
                hosts_to_heal.append(name)

                print(
                    f"[AUTO-HEAL] {name} | "
                    f"Attempt {heal_attempts[name]}/{max_attempts}"
                )

            else:
                print(
                    f"[ESCALATE] {name} | "
                    f"Maximum {max_attempts} attempts reached"
                )

                write_report(
                    report_file,
                    f"\n### ESCALATION: {name}\n"
                    f"- Time: {timestamp}\n"
                    f"- Attempts: {attempts}\n"
                    "- Status: MANUAL INTERVENTION REQUIRED"
                )

        if hosts_to_heal:
            run_ansible(hosts_to_heal)

        elif not drifted and not unreachable:
            print("[OK] All devices are compliant.")

        # CSV logging
        csv_rows = []

        for result in results:
            name = result["device"]
            status = result["status"]
            action = "NONE"

            if status == "DRIFT":
                if name in hosts_to_heal:
                    action = "AUTO_HEAL"
                elif name in drifted:
                    action = "ESCALATE"

            elif name in recovered:
                action = "VERIFIED_RECOVERED"

            elif status == "UNREACHABLE":
                action = "CHECK_CONNECTION"

            csv_rows.append({
                "timestamp": timestamp,
                "cycle": cycle,
                "device": name,
                "check": result["check"],
                "status": status,
                "action": action,
                "detail": result["detail"].replace("\n", " ")
            })

        # Add recovery records to CSV
        for name in recovered:
            csv_rows.append({
                "timestamp": timestamp,
                "cycle": cycle,
                "device": name,
                "check": "INCIDENT_RECOVERY",
                "status": "VERIFIED_RECOVERED",
                "action": "VERIFIED_RECOVERED",
                "detail": "Incident closed successfully"
            })

        write_csv(csv_file, csv_rows)

        elapsed = time.time() - start

        print("[CYCLE SUMMARY]")
        print("Cycle:", cycle)
        print("Drifted:", len(drifted))
        print("Unreachable:", len(unreachable))
        print("Polling time:", f"{elapsed:.2f} seconds")
        print("Next polling:", poll_interval, "seconds")

        time.sleep(poll_interval)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[STOP] Guardian stopped.")
