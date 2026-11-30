"""Helper CLI wizard to link your Android phone wirelessly to Jarvis."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import android_manager


def main():
    print("=" * 60)
    print("   JARVIS ANDROID WIRELESS SETUP WIZARD")
    print("=" * 60)

    # 1. Check existing connection
    status = android_manager.get_device_status()
    if status.get("connected"):
        print("\n[OK] Phone is already connected and ready!")
        for d in status.get("devices", []):
            print(f"  - Device: {d['id']} ({d['state']})")
        print("\nJarvis is ready to control your phone hands-free.")
        return

    # Check command-line args
    if len(sys.argv) >= 2:
        if sys.argv[1].lower() == "pair" and len(sys.argv) >= 5:
            ip, port, code = sys.argv[2], int(sys.argv[3]), sys.argv[4]
            print(f"Pairing with {ip}:{port} using code {code}...")
            pair_res = android_manager.pair_phone(ip, port, code)
            print(f"Pair result: {pair_res}")
            return
        elif ":" in sys.argv[1]:
            parts = sys.argv[1].split(":")
            ip = parts[0]
            port = int(parts[1]) if len(parts) > 1 else 5555
            print(f"Connecting to {ip}:{port}...")
            res = android_manager.connect_phone(ip, port)
            print(f"Connect result: {res}")
            return
        elif len(sys.argv) >= 3:
            ip = sys.argv[1]
            port = int(sys.argv[2])
            print(f"Connecting to {ip}:{port}...")
            res = android_manager.connect_phone(ip, port)
            print(f"Connect result: {res}")
            return

    # Interactive wizard
    print("\nHow would you like to link your Android phone?")
    print("  [1] Standard Wireless Debugging (IP + Port, e.g. 192.168.1.x:5555)")
    print("  [2] Android 11+ Pair with 6-digit Code (Pair device with pairing code)")
    print("  [3] Auto-switch plugged-in USB cable to Wireless (Unplug cable after)")
    print("  [4] Exit")

    choice = input("\nEnter choice [1-4]: ").strip()

    if choice == "1":
        ip = input("Enter Phone IP address (e.g. 192.168.1.50): ").strip()
        port_str = input("Enter Port [default 5555]: ").strip()
        port = int(port_str) if port_str else 5555
        res = android_manager.connect_phone(ip, port)
        print(f"\nResult: {res}")
        if res.get("ok"):
            print("Successfully connected! Jarvis can now open apps and control your phone.")
        else:
            print("Could not connect. Make sure your phone and PC are on the same Wi-Fi network.")

    elif choice == "2":
        print("\nOn your phone, go to:")
        print("  Settings -> Developer Options -> Wireless Debugging -> 'Pair device with pairing code'")
        ip = input("Enter IP address from pairing dialog: ").strip()
        port = int(input("Enter Port from pairing dialog: ").strip())
        code = input("Enter 6-digit pairing code: ").strip()

        print("\nPairing...")
        pair_res = android_manager.pair_phone(ip, port, code)
        print(f"Pairing: {pair_res}")

        if pair_res.get("ok"):
            connect_port_str = input("\nNow enter the main Wireless Debugging port (shown on main screen): ").strip()
            connect_port = int(connect_port_str) if connect_port_str else 5555
            res = android_manager.connect_phone(ip, connect_port)
            print(f"Connect: {res}")

    elif choice == "3":
        print("\nChecking for USB connected devices...")
        try:
            p = android_manager._run_adb("tcpip", "5555")
            print(p.stdout.strip())
            print("\nTCP/IP mode 5555 enabled! You can now unplug the USB cable.")
            ip = input("Enter your phone's Wi-Fi IP address: ").strip()
            res = android_manager.connect_phone(ip, 5555)
            print(f"Connect: {res}")
        except Exception as e:
            print(f"Error: {e}")

    else:
        print("Cancelled.")


if __name__ == "__main__":
    main()
