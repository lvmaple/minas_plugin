"""Exercise the NAS temperature collector against a temporary sysfs tree."""
from pathlib import Path
import runpy
import tempfile
import unittest


SOURCE = Path(__file__).resolve().parents[1] / "xiaomi-nas-plugin-sysmon/files/httpd.py"
read_temps = runpy.run_path(str(SOURCE))["read_temps"]


class SysmonTemperatureTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def sensor(self, folder, **files):
        directory = self.root / folder
        directory.mkdir(parents=True)
        for name, value in files.items():
            (directory / name).write_text(str(value) + "\n", encoding="ascii")

    def test_hwmon_uses_the_full_channel_number_for_labels(self):
        self.sensor("hwmon/hwmon0", name="nvme", temp1_input=42000, temp1_label="Composite",
                    temp2_input=37500, temp10_input=45500, temp10_label="Controller")
        self.assertEqual({x["label"]: x["celsius"] for x in read_temps(self.root)},
                         {"Composite": 42.0, "temp2": 37.5, "Controller": 45.5})

    def test_thermal_cpu_is_visible_alongside_nvme_and_two_disks(self):
        self.sensor("hwmon/hwmon0", name="nvme", temp1_input=43000, temp1_label="Composite")
        self.sensor("hwmon/hwmon1", name="drivetemp", temp1_input=40000)
        self.sensor("hwmon/hwmon2", name="drivetemp", temp1_input=41000)
        self.sensor("thermal/thermal_zone0", type="cpu-thermal", temp=51900)
        sensors = read_temps(self.root)
        self.assertEqual([s["label"] for s in sensors], ["Composite", "硬盘1", "硬盘2", "CPU"])
        self.assertEqual(sensors[-1]["celsius"], 51.9)

    def test_thermal_does_not_duplicate_hwmon_or_hide_other_chips(self):
        self.sensor("hwmon/hwmon0", name="cpu_thermal", temp1_input=52000)
        self.sensor("thermal/thermal_zone0", type="cpu-thermal", temp=51900)
        self.sensor("thermal/thermal_zone1", type="board", temp=38000)
        self.assertEqual([(s["label"], s["source"]) for s in read_temps(self.root)],
                         [("CPU", "hwmon"), ("board", "thermal")])
