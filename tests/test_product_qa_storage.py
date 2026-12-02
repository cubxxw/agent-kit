from __future__ import annotations
import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / 'skills/product-qa/scripts/agent_qa.py'
VOLUME = '00000000-0000-4000-8000-000000000000'

class PreparedBuildStorageTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location('qa_storage', SCRIPT)
        self.qa = importlib.util.module_from_spec(spec);spec.loader.exec_module(self.qa)
        self.tmp = tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)/'home';self.home.mkdir()
        self.private = Path(self.tmp.name)/'private';self.private.mkdir(mode=0o700)
        self.home_patch = patch.object(Path,'home',return_value=self.home);self.home_patch.start();self.addCleanup(self.home_patch.stop)
        self.settings = self.home/'.config/agent-qa/storage.json';self.settings.parent.mkdir(parents=True)
        self.info = {'privateRoot':str(self.private),'volumeUUID':VOLUME,'encrypted':True,'ownersEnabled':True}
    def configure(self, **overrides):
        self.settings.write_text(json.dumps({'version':1,'private_root':str(self.private),'volume_uuid':VOLUME,**overrides}));self.settings.chmod(0o600)
    def result(self, **overrides):
        return subprocess.CompletedProcess([],0,json.dumps({**self.info,**overrides}),'')
    def test_unconfigured_install_keeps_legacy_location(self):
        with patch.object(self.qa.subprocess,'run') as guard:
            root=self.qa.prepared_build_root('tormie')
        self.assertEqual(root.parent,self.home/'.local/share/agent-qa/builds/tormie');self.assertTrue(root.is_dir());guard.assert_not_called()
    def test_inaccessible_existing_settings_never_fall_back(self):
        self.configure()
        original_lstat = os.lstat
        original_stat = os.stat
        def denied(path, *args, **kwargs):
            if Path(path) == self.settings:
                raise PermissionError('settings metadata denied')
            return original_lstat(path, *args, **kwargs)
        def denied_stat(path, *args, **kwargs):
            if Path(path) == self.settings:
                raise PermissionError('settings metadata denied')
            return original_stat(path, *args, **kwargs)
        with patch.object(self.qa.os, 'lstat', side_effect=denied), patch.object(self.qa.os, 'stat', side_effect=denied_stat), patch.object(self.qa.subprocess, 'run') as guard:
            with self.assertRaises(self.qa.QAError):
                self.qa.prepared_build_root('tormie')
            guard.assert_not_called()
        self.assertFalse((self.home/'.local/share/agent-qa/builds').exists())
        self.assertFalse((self.private/'Caches').exists())
    def test_configured_cache_is_external_and_profile_is_unchanged(self):
        self.configure();profile=self.settings.with_name('projects.json');profile.write_text('untouched-profile')
        with patch.object(self.qa.subprocess,'run',return_value=self.result()) as guard:
            root=self.qa.prepared_build_root('tormie')
        self.assertEqual(root.parent,self.private/'Caches/agent-qa-builds/tormie');self.assertEqual(root.stat().st_mode&0o777,0o700)
        self.assertEqual(profile.read_text(),'untouched-profile');self.assertFalse((self.home/'.local/share/agent-qa/builds').exists())
        self.assertEqual(guard.call_args.args[0][-1],'check')
    def test_configured_storage_failure_never_falls_back(self):
        self.configure()
        cases=[subprocess.CompletedProcess([],1,'','offline'),subprocess.CompletedProcess([],0,'invalid-json',''),self.result(volumeUUID='wrong'),self.result(volumeUUID=True),self.result(encrypted=False)]
        for result in cases:
            with self.subTest(result=result.returncode,body=result.stdout),patch.object(self.qa.subprocess,'run',return_value=result):
                with self.assertRaises(self.qa.QAError):self.qa.prepared_build_root('tormie')
                self.assertFalse((self.home/'.local/share/agent-qa/builds').exists());self.assertFalse((self.private/'Caches').exists())
        outside=Path(self.tmp.name)/'outside';outside.mkdir();(self.private/'Caches').symlink_to(outside)
        with patch.object(self.qa.subprocess,'run',return_value=self.result()):
            with self.assertRaises(self.qa.QAError):self.qa.prepared_build_root('tormie')
        self.assertFalse((outside/'agent-qa-builds').exists())
    def test_unsafe_settings_and_project_are_rejected_before_guard(self):
        for change in [{'private_root':'relative'},{'volume_uuid':'invalid'},{'unexpected':True},{'version':True}]:
            self.configure(**change)
            with self.subTest(change=change),patch.object(self.qa.subprocess,'run') as guard:
                with self.assertRaises(self.qa.QAError):self.qa.prepared_build_root('tormie')
                guard.assert_not_called()
        self.configure();self.settings.chmod(0o644)
        with patch.object(self.qa.subprocess,'run') as guard:
            with self.assertRaises(self.qa.QAError):self.qa.prepared_build_root('tormie')
            guard.assert_not_called()
        self.settings.unlink();self.settings.symlink_to(self.private/'missing')
        with patch.object(self.qa.subprocess,'run') as guard:
            with self.assertRaises(self.qa.QAError):self.qa.prepared_build_root('tormie')
            guard.assert_not_called()
        with patch.object(self.qa.subprocess,'run') as guard:
            with self.assertRaises(self.qa.QAError):self.qa.prepared_build_root('../../bad')
            guard.assert_not_called()
