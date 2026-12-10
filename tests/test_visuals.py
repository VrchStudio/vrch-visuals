import importlib.util
import json
from pathlib import Path
import shutil
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('visuals', ROOT / 'tools/visuals.py')
visuals = importlib.util.module_from_spec(spec)
spec.loader.exec_module(visuals)


class VisualsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / 'library'
        shutil.copytree(ROOT, self.root, ignore=shutil.ignore_patterns('.git', '.venv', '__pycache__', 'node_modules', 'dist', '.test-output'))

    def tearDown(self):
        self.tmp.cleanup()

    def change(self, relative, fn):
        path = self.root / relative
        data = json.loads(path.read_text())
        fn(data)
        path.write_text(json.dumps(data))

    def test_baseline(self):
        self.assertEqual(visuals.check(self.root), {'definitions':112,'thumbnails':125,'order':118,'selected':112,'choreography':10,'export_files':240})
        baseline = visuals.read(self.root / 'tests/migration-baseline.json')['visuals']
        definitions = {visuals.read(path)['scene_id']: path
                       for path in (self.root / 'visuals').glob('*/definition.json')}
        retained = definitions.keys() & baseline.keys()
        self.assertEqual(len(retained), 35)
        for sid in retained:
            self.assertEqual(visuals.sha(definitions[sid]), baseline[sid]['sha256'])

        selected = visuals.read(self.root / 'catalog/selection.json')['items']
        other = [row['scene_id'] for row in selected if row['collection'] == 'other']
        self.assertEqual(len(other), 77)
        ancestors = []
        for sid in other:
            folder = definitions[sid].parent
            metadata = visuals.read(folder / 'visual.json')
            ancestors.extend(ref['key'] for ref in metadata['provenance']['derived_from']
                             if ref['key'].startswith('visual:local.'))
        self.assertEqual(len(set(ancestors)), 77)

    def test_hash_change_rejected(self):
        self.change('visuals/bitmap/definition.json', lambda d: d.update(title='Changed'))
        with self.assertRaisesRegex(ValueError, 'JCS hash'):
            visuals.check(self.root)

    def test_disabled_and_unknown_signal_rejected(self):
        path = self.root / 'visuals/bitmap/definition.json'
        original = path.read_text()
        for signal in ['audio.spectrum', 'audio.not-real']:
            path.write_text(original)
            self.change(str(path.relative_to(self.root)), lambda d: d['signals'].append({'id':signal,'type':'texture','optional':True,'default':0}))
            with self.assertRaisesRegex(ValueError, 'disabled or unknown signal'):
                visuals.check(self.root)

    def test_invalid_analysis_rejected(self):
        self.change('visuals/bitmap/definition.json', lambda d: d.update(analysis_requirements=[{'kind':'unknown','source_input':0,'topology':'vrch.pose-landmarks@1','history_ms':0}]))
        with self.assertRaises(ValueError):
            visuals.check(self.root)

    def test_order_missing_unknown_and_duplicate(self):
        path = self.root / 'catalog/order.json'
        original = path.read_text()
        for mutate in [lambda d:d.pop(next(iter(d))), lambda d:d.update(unknown=63), lambda d:d.update({next(iter(d)):1})]:
            path.write_text(original)
            self.change('catalog/order.json', mutate)
            with self.assertRaisesRegex(ValueError, 'Order'):
                visuals.check(self.root)

    def test_invalid_collection_and_choreography(self):
        self.change('catalog/selection.json', lambda d: d['items'][0].update(collection='unknown'))
        with self.assertRaisesRegex(ValueError, 'collection'):
            visuals.check(self.root)
        shutil.copyfile(ROOT / 'catalog/selection.json', self.root / 'catalog/selection.json')
        self.change(visuals.AUDIO_NOTES, lambda d: d['entries'][0].update(bindings=[]))
        with self.assertRaisesRegex(ValueError, 'choreography bindings'):
            visuals.check(self.root)

    def test_audio_report_follows_definition_and_preserves_authored_notes(self):
        before = visuals.audio_report(self.root)
        notes = visuals.read(self.root / visuals.AUDIO_NOTES)
        for source, generated in zip(notes['entries'], before['entries'], strict=True):
            self.assertEqual(source, {k:v for k,v in generated.items() if k != 'bindings'})
        self.change('visuals/mosaic/definition.json',
                    lambda d: d['default_bindings'][0].update(depth=0.123))
        after = visuals.audio_report(self.root)
        changed = [right for left, right in zip(before['entries'], after['entries'], strict=True) if left != right]
        self.assertEqual([row['scene_id'] for row in changed], ['vrch.mosaic'])
        self.assertEqual(changed[0]['bindings'][0]['depth'], 0.123)

    def test_provenance_pin_survives_matching_metadata_edit(self):
        # ai-derived -> human-edit is namespace-valid, but migration trust provenance is pinned.
        self.change('visuals/pulse-ridges/definition.json', lambda d:d['provenance'].update(kind='human-edit'))
        p = self.root / 'visuals/pulse-ridges/definition.json'
        import subprocess
        out = subprocess.check_output(['node', str(self.root / 'tools/check_engine.cjs')], input=json.dumps([json.loads(p.read_text())]), text=True)
        digest = json.loads(out)['results'][0]['content_hash']
        self.change('visuals/pulse-ridges/visual.json', lambda d:d.update(provenance={'kind':'human-edit'},content_hash=digest))
        with self.assertRaisesRegex(ValueError, 'pinned provenance'):
            visuals.check(self.root)

    def test_metadata_and_thumbnail_validation(self):
        self.change('visuals/bitmap/visual.json', lambda d:d.update(license='unknown'))
        from jsonschema import ValidationError
        with self.assertRaises((ValidationError, ValueError)):
            visuals.check(self.root)
        shutil.copyfile(ROOT / 'visuals/bitmap/visual.json', self.root / 'visuals/bitmap/visual.json')
        (self.root / 'thumbnails').mkdir(exist_ok=True)
        (self.root / 'thumbnails/extra.png').write_bytes(b'extra')
        with self.assertRaisesRegex(ValueError, 'Unreferenced'):
            visuals.check(self.root)

    def test_official_guide_and_square_thumbnail(self):
        from PIL import Image
        guide = self.root / 'visuals/mosaic/guide.md'
        original = guide.read_text()
        guide.write_text(' ')
        with self.assertRaisesRegex(ValueError, 'empty guide.md'):
            visuals.check(self.root)
        guide.write_text(original)
        with Image.new('RGB', (12, 6)) as image:
            image.save(self.root / 'visuals/mosaic/thumbnails/selector-vrch.mosaic.webp')
        with self.assertRaisesRegex(ValueError, 'non-square thumbnail'):
            visuals.check(self.root)

    def test_engine_digest_and_whitelist(self):
        (self.root / 'engine/private.py').write_text('# must not be copied')
        with self.assertRaisesRegex(ValueError, 'Unexpected engine'):
            visuals.check(self.root)
        (self.root / 'engine/private.py').unlink()
        with (self.root / 'engine/vrch_pages_scene_contract.js').open('a') as stream:
            stream.write('\n// modified\n')
        with self.assertRaisesRegex(ValueError, 'Engine digest'):
            visuals.check(self.root)

    def test_export_exact_bytes_preserves_unmanaged_and_retries(self):
        destination = Path(self.tmp.name) / 'pages'
        fixture = destination / visuals.PAGES_PRESETS / 'definitions/passthrough.definition.json'
        fixture.parent.mkdir(parents=True)
        fixture.write_bytes(b'Pages-owned')
        for _ in range(2):
            visuals.export(destination, self.root)
            for source, target in visuals.owned_files(self.root).items():
                if source == visuals.AUDIO_REPORT:
                    expected = visuals.report_bytes(self.root)
                elif source.startswith('thumbnails/'):
                    expected = visuals.legacy_thumbnails(self.root)[source.split('/')[1]].read_bytes()
                else:
                    expected = (self.root/source).read_bytes()
                self.assertEqual(expected, (destination/target).read_bytes())
                self.assertEqual((destination/target).stat().st_mode & 0o777, 0o644)
            self.assertEqual(fixture.read_bytes(), b'Pages-owned')
        before = {p.relative_to(destination):p.read_bytes() for p in destination.rglob('*') if p.is_file()}
        self.change('visuals/bitmap/definition.json', lambda d:d.update(title='Bad hash'))
        with self.assertRaises(ValueError):
            visuals.export(destination, self.root)
        self.assertEqual(before, {p.relative_to(destination):p.read_bytes() for p in destination.rglob('*') if p.is_file()})

    def test_duplicate_json_and_export_path(self):
        (self.root/'catalog/order.json').write_text('{"same":0,"same":1}')
        with self.assertRaisesRegex(ValueError, 'duplicate JSON key'):
            visuals.check(self.root)


if __name__ == '__main__':
    unittest.main()
