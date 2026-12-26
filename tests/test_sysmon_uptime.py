"""The dashboard reports host uptime even when the plugin just started."""
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import mock_open, patch


SOURCE = Path(__file__).resolve().parents[1] / "xiaomi-nas-plugin-sysmon/files/httpd.py"
spec = importlib.util.spec_from_file_location("sysmon_uptime", SOURCE)
backend = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backend)


class SysmonUptimeTests(unittest.TestCase):
    def test_info_reports_kernel_uptime_on_first_request(self):
        sensors = dict(read_proc_meminfo=lambda: {"MemTotal": 1024}, read_ups=dict,
                       cpu_percent=lambda: 0, read_loadavg=list, disk_usage=lambda path: {},
                       read_temps=list, read_fans=list, read_docker=dict)
        uptime = mock_open(read_data="259201.83 945672.20\n")
        with patch.multiple(backend, **sensors), patch.object(backend, "open", uptime, create=True):
            self.assertEqual(backend.collect_info()["data"]["uptime_sec"], 259201)
        self.assertEqual(uptime.call_args.args[0], "/proc/uptime")
