"""Windows hotspot regression tests. No adapters or services are changed."""
import ctypes
import importlib.util
import socket
import struct
import subprocess
import sys
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

if sys.platform != "win32":
    raise unittest.SkipTest("Windows networking APIs required")

loader = SourceFileLoader("assistant", str(Path(__file__).resolve().parents[1] / "ITU_Net_Assistant.pyw"))
app = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(app)

GATEWAY = "192.168.137.1"
ETH = dict(name="Ethernet", if_index=12, if_type=6, oper_status=1,
           guid="{aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa}", ipv4=["192.0.2.2"])


class PowerShellTests(unittest.TestCase):
    def test_invalid_adapter_id_never_enters_powershell(self):
        with patch.object(app, "run_cmd") as command:
            with self.assertRaises(ValueError):
                app.run_network_recovery(dict(ETH, guid="invalid"), hotspot=True)
            command.assert_not_called()

    def test_recovery_script_with_simulated_windows_state(self):
        test_folder = Path(__file__).resolve().parent
        script = (test_folder.parent / "network_recovery.ps1").read_text(encoding="utf-8")
        cases = (test_folder / "recovery_cases.ps1").read_text(encoding="utf-8")
        result = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                                 script + "\n" + cases], capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "PASS")


class UdpTableTests(unittest.TestCase):
    def test_interface_filter_port_byte_order_and_resize(self):
        rows = [(GATEWAY, 67), ("0.0.0.0", 53), (GATEWAY, 5353), ("10.0.0.1", 67)]
        data = struct.pack("<I", len(rows)) + b"".join(
            struct.pack("!4sH2x", socket.inet_aton(ip), port) for ip, port in rows
        )

        def read_table(buf, size, ordered):
            if len(buf) < 8192:
                ctypes.cast(size, ctypes.POINTER(ctypes.c_uint32))[0] = 8192
                return 122
            buf[:len(data)] = data
            return 0

        with patch.object(app, "_iphlpapi", SimpleNamespace(GetUdpTable=read_table)):
            self.assertEqual(app.get_hotspot_udp_ports(GATEWAY), {53, 67})
            self.assertEqual(app.get_hotspot_udp_ports("10.0.0.2"), {53})

    def test_api_failure_is_unknown(self):
        with patch.object(app, "_iphlpapi", SimpleNamespace(GetUdpTable=lambda *_: 5)):
            self.assertIsNone(app.get_hotspot_udp_ports(GATEWAY))


class HealthTests(unittest.TestCase):
    def setUp(self):
        self.worker = app.NetworkWorker(SimpleNamespace(data={
            "auto_hotspot_manage": True, "wifi_sleep_guard": False, "adapter_name": "Ethernet"
        }))
        self.worker.status = app.Status.ACTIVE
        self.worker.get_hotspot_virtual_adapter = Mock(return_value=(True, GATEWAY, "Wi-Fi Direct"))
        self.worker._probe_hotspot_sharing = Mock(return_value="ok")
        self.worker._start_or_restart_hotspot_ps = Mock(return_value=subprocess.CompletedProcess([], 0, "STARTED", ""))
        self.enterContext(patch.object(app, "enumerate_adapters", return_value=[ETH]))
        self.repair = self.enterContext(patch.object(app, "run_network_recovery",
                                        return_value=subprocess.CompletedProcess([], 0, "NONE", "")))
        self.ports = self.enterContext(patch.object(app, "get_hotspot_udp_ports", return_value={53, 67}))
        self.services = self.enterContext(patch.object(app, "get_service_status", return_value=(app.SERVICE_RUNNING, 0)))
        self.command = self.enterContext(patch.object(app, "run_cmd", return_value=subprocess.CompletedProcess([], 0, "", "")))
        self.enterContext(patch.object(app, "get_hotspot_clients_count", return_value=(0, [])))

    def run_worker(self):
        self.assertTrue(self.worker._hotspot_lock.acquire(False))
        self.worker._hotspot_worker()
        self.assertFalse(self.worker._hotspot_lock.locked())

    def test_ambiguous_share_stops_restarts(self):
        self.ports.return_value = set()
        self.worker._probe_hotspot_sharing.return_value = "no_reply"
        self.repair.return_value = subprocess.CompletedProcess([], 1, "", "Other share")
        with self.assertLogs(level="WARNING") as logs:
            self.run_worker()
            self.assertFalse(self.worker.hotspot_circuit_open)
            self.run_worker()
        self.assertTrue(self.worker.hotspot_circuit_open)
        self.assertIn("UDP 67", logs.output[0])
        self.assertIn("UDP 53", logs.output[0])
        self.worker._start_or_restart_hotspot_ps.assert_not_called()
        self.command.assert_not_called()

    def test_repair_rechecks_dhcp_and_dns_before_success(self):
        self.ports.return_value = set()
        self.worker._probe_hotspot_sharing.return_value = "no_reply"
        self.repair.return_value.stdout = "STOPPING {id}\nCLEARED\nON"
        with self.assertLogs(level="WARNING"):
            self.run_worker()
            self.repair.assert_not_called()
            self.run_worker()
        self.repair.assert_called_once_with(ETH, hotspot=True)
        self.worker._start_or_restart_hotspot_ps.assert_not_called()
        self.assertFalse(self.worker._hotspot_dns_verified)
        self.assertFalse(self.worker.hotspot_circuit_open)
        self.ports.return_value = {53, 67}
        self.worker._probe_hotspot_sharing.return_value = "ok"
        self.run_worker()
        self.assertTrue(self.worker._hotspot_dns_verified)
        self.assertEqual(self.worker._hotspot_unhealthy_attempts, 0)

    def test_missing_ip_checks_stale_role_and_defers_busy_repair(self):
        self.worker.get_hotspot_virtual_adapter.return_value = True, None, "Wi-Fi Direct"
        self.repair.return_value.stdout = "WAIT"
        with self.assertLogs(level="WARNING"):
            self.run_worker()
            self.repair.assert_not_called()
            self.run_worker()
        self.repair.assert_called_once()
        self.worker._start_or_restart_hotspot_ps.assert_not_called()
        self.assertFalse(self.worker.hotspot_circuit_open)

    def test_no_stale_role_uses_normal_restart(self):
        self.ports.return_value = set()
        self.worker._probe_hotspot_sharing.return_value = "no_reply"
        with self.assertLogs(level="WARNING"):
            self.run_worker()
            self.run_worker()
        self.repair.assert_called_once()
        self.worker._start_or_restart_hotspot_ps.assert_called_once_with(force_restart=True)

    def test_repair_timeout_only_requests_start(self):
        self.repair.side_effect = subprocess.TimeoutExpired("powershell", 110)
        with self.assertLogs(level="ERROR"):
            self.assertTrue(self.worker._repair_stale_hotspot_share())
        self.worker._start_or_restart_hotspot_ps.assert_called_once_with(force_restart=False)
        self.assertTrue(self.worker.hotspot_circuit_open)

    def test_paused_or_busy_ethernet_suppresses_cleanup(self):
        self.worker.status = app.Status.PASSIVE
        self.assertTrue(self.worker._repair_stale_hotspot_share())
        self.worker.status = app.Status.ACTIVE
        with self.worker._reset_lock:
            self.assertTrue(self.worker._repair_stale_hotspot_share())
        self.worker.config.data["auto_hotspot_manage"] = False
        self.assertTrue(self.worker._repair_stale_hotspot_share())
        self.repair.assert_not_called()

    def test_good_check_clears_previous_dead_listener_evidence(self):
        self.ports.side_effect = [set(), {53, 67}, set()]
        self.worker._probe_hotspot_sharing.side_effect = ["no_reply", "ok", "no_reply"]
        with self.assertLogs(level="WARNING"):
            for _ in range(3):
                self.run_worker()
        self.repair.assert_not_called()
        self.worker._start_or_restart_hotspot_ps.assert_not_called()

    def test_missing_dhcp_even_with_dns_reply(self):
        self.ports.return_value = {53}
        with self.assertLogs(level="WARNING"):
            self.run_worker()
            self.worker._start_or_restart_hotspot_ps.assert_not_called()
            self.run_worker()
        self.worker._start_or_restart_hotspot_ps.assert_called_once_with(force_restart=True)
        self.repair.assert_not_called()
        self.assertFalse(self.worker._hotspot_dns_verified)
        self.assertEqual(self.worker._hotspot_unhealthy_attempts, 1)

    def test_transient_dns_failure_does_not_interrupt_clients(self):
        self.worker._probe_hotspot_sharing.side_effect = ["no_reply", "ok"]
        with self.assertLogs(level="WARNING"):
            self.run_worker()
        self.run_worker()
        self.assertEqual(self.worker._hotspot_sharing_failures, 0)
        self.worker._start_or_restart_hotspot_ps.assert_not_called()

    def test_table_read_failure_does_not_trigger_restart(self):
        self.ports.return_value = None
        self.run_worker()
        self.run_worker()
        self.worker._start_or_restart_hotspot_ps.assert_not_called()
        self.assertTrue(self.worker._hotspot_dns_verified)

    def test_start_needs_separate_verification(self):
        self.worker.get_hotspot_virtual_adapter.side_effect = [
            (False, None, None), (True, GATEWAY, "Wi-Fi Direct")
        ]
        self.run_worker()
        self.assertFalse(self.worker._hotspot_dns_verified)
        self.assertEqual(self.worker._hotspot_unhealthy_attempts, 1)
        self.run_worker()
        self.assertTrue(self.worker._hotspot_dns_verified)
        self.assertEqual(self.worker._hotspot_unhealthy_attempts, 0)

    def test_service_recovery_requires_confirmed_stop(self):
        self.worker._stop_hotspot_ps = Mock(return_value=False)
        with self.assertLogs(level="WARNING"):
            self.worker._recover_hotspot_services()
        self.command.assert_not_called()

    def test_stop_timeout_never_kills_service_host(self):
        self.worker._stop_hotspot_ps = Mock(return_value=True)
        self.command.side_effect = subprocess.TimeoutExpired("net", 15)
        with self.assertLogs(level="WARNING"):
            self.worker._recover_hotspot_services()
        self.assertEqual([c.args[0] for c in self.command.call_args_list], [["net", "stop", "icssvc"]])

    def test_ipnat_31_does_not_permanently_disable_hotspot(self):
        self.services.return_value = (app.SERVICE_STOPPED, 31)
        with self.assertLogs(level="ERROR"):
            self.worker._trip_hotspot_circuit()
        self.worker._hotspot_circuit_opened_at -= self.worker.HOTSPOT_CIRCUIT_RETRY + 1
        self.worker._wifi_hw_present = True
        self.worker.has_wifi_hardware = Mock(return_value=True)
        self.services.return_value = (app.SERVICE_RUNNING, 0)
        self.worker.manage_hotspot(adapters=[], wait=True)
        self.assertFalse(self.worker.hotspot_circuit_open)
        self.worker._start_or_restart_hotspot_ps.assert_not_called()


class EthernetTests(unittest.TestCase):
    def setUp(self):
        self.worker = app.NetworkWorker(SimpleNamespace(data={
            "auto_ethernet_repair": True, "adapter_name": "Ethernet", "auto_hotspot_manage": False
        }))
        self.enterContext(patch.object(app, "enumerate_adapters", return_value=[ETH]))
        self.enterContext(patch.object(app, "get_adapter_rx_stats", return_value=None))
        self.enterContext(patch.object(app.time, "sleep"))
        self.worker._stop_event.wait = Mock(return_value=False)
        self.worker._raw_check = Mock(side_effect=[False, True])
        self.command = self.enterContext(patch.object(app, "run_cmd",
                                         return_value=subprocess.CompletedProcess([], 0, "", "")))
        self.renew = self.enterContext(patch.object(app, "run_network_recovery",
                                       return_value=subprocess.CompletedProcess([], 0, "RENEW 1002", "")))

    def test_successful_renew_avoids_reset(self):
        with self.assertLogs(level="WARNING") as logs:
            self.worker.reset_adapter_logic()
        self.renew.assert_called_once_with(ETH, hotspot=False)
        self.assertIn("DHCP reddi", logs.output[0])
        self.command.assert_not_called()
        self.assertEqual(self.worker.status, app.Status.ACTIVE)
        self.assertEqual(self.worker._reset_streak, 0)

    def test_renew_exit_code_is_not_connectivity(self):
        self.worker._raw_check.side_effect = [False, False, True]
        with self.assertLogs(level="WARNING"):
            self.worker.reset_adapter_logic()
        self.assertEqual([call.args[0][-1] for call in self.command.call_args_list], ["disable", "enable"])
        self.assertEqual(self.worker.status, app.Status.ACTIVE)

    def test_failed_renew_rechecks_access(self):
        self.renew.side_effect = subprocess.TimeoutExpired("powershell", 25)
        with self.assertLogs(level="WARNING"):
            self.worker.reset_adapter_logic()
        self.command.assert_not_called()
        self.assertEqual(self.worker.status, app.Status.ACTIVE)

    def test_user_pause_during_renew_cancels_toggle(self):
        def pause(*args, **kwargs):
            self.worker.is_active = False
            return subprocess.CompletedProcess([], 0, "SKIP", "")
        self.renew.side_effect = pause
        self.worker.reset_adapter_logic()
        self.command.assert_not_called()

    def test_disable_error_reenables_once(self):
        self.command.side_effect = [subprocess.CompletedProcess([], 1), subprocess.CompletedProcess([], 0)]
        with self.assertLogs(level="ERROR"):
            self.worker.reset_adapter_logic(is_manual=True)
        self.renew.assert_not_called()
        self.assertEqual([c.kwargs["label"] for c in self.command.call_args_list],
                         ["netsh-disable", "netsh-enable-recovery"])
        self.assertFalse(self.worker._mid_adapter_toggle.is_set())


if __name__ == "__main__":
    unittest.main()
