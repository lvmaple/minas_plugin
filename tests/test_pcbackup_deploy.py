import json
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


PLUGIN = Path(__file__).resolve().parents[1] / 'xiaomi-nas-plugin-pcbackup'
REGISTRATION = runpy.run_path(str(PLUGIN.parent / 'nas-recovery/boot_registration.py'))


class RegistrationTests(unittest.TestCase):
    def test_manual_registration_example_matches_info(self):
        info = json.loads((PLUGIN / 'INFO').read_text(encoding='utf-8'))
        entry = json.loads((PLUGIN / 'deploy/list-entry.json').read_text(encoding='utf-8'))['pcbackup']['info']
        for field in ('version', 'changelog'):
            self.assertEqual(entry[field], info[field], field)

    def register(self, root, info):
        home = root / 'pcbackup'
        ui = home / 'src/ui'
        ui.mkdir(parents=True)
        (home / 'INFO').write_text(json.dumps(info, ensure_ascii=False), encoding='utf-8')
        (ui / 'config').write_bytes((PLUGIN / 'src/ui/config').read_bytes())

        entry = REGISTRATION['registration_entry'](home, 'pcbackup')
        registry = root / 'plugins.list'
        data = REGISTRATION['read_json'](registry)
        data['pcbackup'] = entry
        REGISTRATION['write_json'](registry, data)
        REGISTRATION['write_json'](root / 'rollback/list-entry.json', {'pcbackup': entry})

    def test_registration_and_restore_copy_use_info_without_losing_other_plugins(self):
        with tempfile.TemporaryDirectory(prefix='pcbackup-registration-') as temp:
            root = Path(temp)
            other = {'other': {'info': {'version': '9.0'}}}
            (root / 'plugins.list').write_text(json.dumps(other), encoding='utf-8')
            info = json.loads((PLUGIN / 'INFO').read_text(encoding='utf-8'))
            info.update(version='9.8.7-test', changelog='测试更新说明：恢复与重试')
            self.register(root, info)
            registered = json.loads((root / 'plugins.list').read_text(encoding='utf-8'))
            self.assertEqual(registered['other'], other['other'])
            self.assertEqual(registered['pcbackup']['info']['version'], info['version'])
            self.assertEqual(registered['pcbackup']['info']['changelog'], info['changelog'])
            self.assertEqual(registered['pcbackup']['frontend'],
                             json.loads((PLUGIN / 'src/ui/config').read_text(encoding='utf-8')))
            saved = json.loads((root / 'rollback/list-entry.json').read_text(encoding='utf-8'))
            self.assertEqual(saved['pcbackup'], registered['pcbackup'])

    def test_invalid_info_does_not_overwrite_registration_or_restore_copy(self):
        with tempfile.TemporaryDirectory(prefix='pcbackup-registration-') as temp:
            root = Path(temp)
            original = b'{"other": {"keep": true}}'
            (root / 'plugins.list').write_bytes(original)
            (root / 'rollback').mkdir()
            (root / 'rollback/list-entry.json').write_bytes(original)
            info = json.loads((PLUGIN / 'INFO').read_text(encoding='utf-8'))
            info['version'] = ''
            with self.assertRaisesRegex(ValueError, 'INFO'):
                self.register(root, info)
            self.assertEqual((root / 'plugins.list').read_bytes(), original)
            self.assertEqual((root / 'rollback/list-entry.json').read_bytes(), original)

    def test_partial_json_write_keeps_existing_registry_and_removes_temporary_file(self):
        def fail_after_prefix(_data, stream, **_options):
            stream.write('{"pcbackup":')
            stream.flush()
            raise OSError('fixture JSON write failed')

        with tempfile.TemporaryDirectory(prefix='pcbackup-registration-') as temp:
            root = Path(temp)
            registry = root / 'plugins.list'
            original = b'{"other": {"keep": true}}'
            registry.write_bytes(original)

            with patch.object(json, 'dump', side_effect=fail_after_prefix):
                with self.assertRaisesRegex(OSError, 'fixture JSON write failed'):
                    REGISTRATION['write_json'](registry, {'pcbackup': {'install': True}})

            self.assertEqual(registry.read_bytes(), original)
            self.assertEqual(list(root.iterdir()), [registry])


if __name__ == '__main__':
    unittest.main()
