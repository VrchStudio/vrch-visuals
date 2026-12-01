#!/usr/bin/env python3
"""Check the free visual library or export its owned sources into a Pages layout."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tempfile

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource

ROOT = Path(__file__).resolve().parents[1]
PAGES_PRESETS = 'skills/vrch-shader-editor-v2/presets'
ENGINE_FILES = frozenset(('three.min.js', 'vrch_pages_scene_spec.js', 'vrch_pages_scene_contract.js',
                          'vrch_pages_scene_signal_bus.js', 'vrch_pages_scene_source_binding.js',
                          'vrch_pages_scene_runtime.js'))


def read(path):
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError(f'{path}: duplicate JSON key {key}')
            value[key] = item
        return value
    return json.loads(path.read_text(encoding='utf-8'), object_pairs_hook=unique)


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def local_file(root, relative):
    path = PurePosixPath(relative)
    require(not path.is_absolute() and '..' not in path.parts and '\\' not in relative, 'Unsafe path: ' + relative)
    target = root / relative
    require(target.is_file() and not target.is_symlink() and target.resolve().is_relative_to(root.resolve()), 'Missing or unsafe file: ' + relative)
    return target


def visual_id(meta):
    return meta['id'] if meta['schema_version'] == 0 else meta['visual_id']


def legacy_compatible(folder, meta, definition):
    return (visual_id(meta) == definition['scene_id'] and not any(
        (folder/name).exists() for name in ('look.json', 'treatment.json')))


def metadata(root=ROOT):
    result = {}
    for folder in sorted((root / 'visuals').iterdir()):
        require(folder.is_dir() and not folder.is_symlink(), 'Unexpected visual entry: ' + folder.name)
        item = read(local_file(root, f'visuals/{folder.name}/visual.json'))
        basic = {'definition.json', 'visual.json', 'CHANGELOG.md'}
        names = {p.name for p in folder.iterdir()}
        require(basic <= names, 'Incomplete resource files: ' + folder.name)
        if item['schema_version'] == 0:
            require(names == basic, 'Incomplete or unexpected resource files: ' + folder.name)
            schema = 'visual-meta.v0'
        else:
            schema = 'visual-package.v1'
            require(not (names & {'resource.json', 'signatures'}), 'Generated files in visual source')
            require(item.get('publisher') == 'vrch' and item.get('license') == 'MIT' and item.get('tier') == 'free',
                    'Only official free licensed works may be published')
        Draft202012Validator(read(root / ('schemas/'+schema+'.schema.json'))).validate(item)
        result[folder.name] = item
    require(bool(result), 'No visual resources found')
    return result


AUDIO_REPORT = 'catalog/audio-mapping-v2.json'
AUDIO_NOTES = 'catalog/audio-choreography.json'


def audio_report(root, definitions=None):
    notes = read(local_file(root, AUDIO_NOTES))
    if definitions is None:
        definitions = [read(path) for path in sorted((root/'visuals').glob('*/definition.json'))]
    by_id = {definition['scene_id']: definition for definition in definitions}
    for entry in notes['entries']:
        scene = entry['scene_id']
        require(scene in by_id, 'Unknown choreography visual: ' + scene)
        require('bindings' not in entry, 'Edit choreography bindings in definition.json: ' + scene)
        entry['bindings'] = [binding for binding in by_id[scene]['default_bindings']
                             if binding['signal_id'].startswith('audio.')]
        if 'max_binding_depth' in entry:
            # Keep the published report byte-compatible with the original v2 serialization.
            entry['max_binding_depth'] = entry.pop('max_binding_depth')
    return notes


def report_bytes(root):
    return (json.dumps(audio_report(root), ensure_ascii=False, indent=2) + '\n').encode('utf-8')


def legacy_thumbnails(root, records=None):
    """The legacy selector and scene definitions use a single flat image namespace."""
    if records is None:
        records = metadata(root)
    selected = {item.get('visual_id') or item.get('scene_id'): item.get('thumbnail')
                for item in read(root/'catalog/selection.json')['items']}
    sources = {}
    legacy = set()
    for slug, meta in records.items():
        folder = root/'visuals'/slug
        definition = read(folder/'definition.json')
        if not legacy_compatible(folder, meta, definition):
            continue
        name = visual_id(meta)
        paths = set()
        for ref in filter(None, (selected.get(name), definition['catalog'].get('thumbnail_ref'))):
            prefix = 'scenes/v1/thumbnails/'
            require(ref.startswith(prefix), slug + ': thumbnail must use the Pages path')
            filename = ref[len(prefix):]
            require(filename and '/' not in filename, 'Thumbnail must have a flat filename')
            paths.add(filename)
        listed = set(meta['thumbnails'])
        if meta['schema_version'] == 0:
            require(paths == listed, slug + ': thumbnail metadata differs')
            legacy.update(paths)
        else:
            require(paths <= listed, slug + ': missing legacy thumbnail in portable metadata')
        for filename in sorted(paths):
            path = local_file(root if meta['schema_version'] == 0 else folder, 'thumbnails/' + filename)
            if filename in sources:
                require(path.read_bytes() == sources[filename].read_bytes(), 'Conflicting shared thumbnail: ' + filename)
            sources[filename] = path
    originals = {path.name for path in (root/'thumbnails').glob('*')}
    require(originals == legacy, 'Unreferenced or missing thumbnails')
    return sources


def owned_files(root=ROOT):
    """Adapter from independent resources to the unchanged Pages source layout."""
    files = {f'visuals/{slug}/definition.json': f'{PAGES_PRESETS}/definitions/{slug}.definition.json'
             for slug, meta in metadata(root).items()
             if meta['schema_version'] == 0 or legacy_compatible(root/'visuals'/slug, meta, read(root/'visuals'/slug/'definition.json'))}
    files.update({f'catalog/{name}': f'{PAGES_PRESETS}/{name}'
                  for name in ('selection.json', 'audio-mapping-v2.json', 'order.json')})
    files.update({f'thumbnails/{name}': f'static/scenes/v1/thumbnails/{name}'
                  for name in legacy_thumbnails(root)})
    return files


def check(root=ROOT, *, preview=False):
    engine = read(root / 'engine/ENGINE_SOURCE.json')
    require(set(engine['files']) == ENGINE_FILES, 'Engine whitelist changed')
    require({p.name for p in (root / 'engine').iterdir()} == ENGINE_FILES | {'ENGINE_SOURCE.json'}, 'Unexpected engine files')
    for name, item in engine['files'].items():
        require(sha(local_file(root, 'engine/' + name)) == item['sha256'], 'Engine digest mismatch: ' + name)
    lint = subprocess.run(['node', str(root / 'tools/shader_lint.cjs')], text=True, capture_output=True)
    require(lint.returncode == 0, lint.stderr.strip())
    records = metadata(root)
    baseline = read(root / 'tests/migration-baseline.json')
    definitions = {slug: read(local_file(root, f'visuals/{slug}/definition.json')) for slug in records}
    result = subprocess.run(['node', str(root / 'tools/check_engine.cjs')], input=json.dumps(list(definitions.values())), text=True, capture_output=True)
    require(result.returncode == 0, result.stderr.strip())
    engine_result = json.loads(result.stdout)
    checked = {row['id']: row for row in engine_result['results']}
    schemas = engine_result['schemas']
    registry = Registry().with_resources((value['$id'], Resource.from_contents(value)) for value in schemas.values())
    validator = Draft202012Validator(schemas['scene-definition.schema.json'], registry=registry, format_checker=FormatChecker())
    selection = read(root / 'catalog/selection.json')
    order = read(root / 'catalog/order.json')
    audio = audio_report(root, definitions.values())
    ids = {d['scene_id'] for d in definitions.values()}
    identities = {visual_id(meta) for meta in records.values()}
    require(len(identities) == len(records), 'Duplicate visual_id')
    require(len({(row['id'],row['content_hash']) for row in engine_result['results']}) == len(ids),
            'Conflicting definitions for the same scene_id')
    retained = set(baseline['pages_retained_ids'])
    require(not identities & retained and set(order) == identities | retained, 'Order must cover the library and all six Pages fixtures')
    require(all(type(i) is int for i in order.values()) and sorted(order.values()) == list(range(len(order))), 'Order positions must be unique and contiguous')
    collections = [item['id'] for item in selection['collections']]
    groups = [item['id'] for item in selection['groups']]
    families = [item['id'] for item in selection['families']]
    require(len(collections) == len(set(collections)) and len(groups) == len(set(groups)) and len(families) == len(set(families)), 'Duplicate selection grouping')
    selected = set()
    for item in selection['items']:
        sid = item.get('visual_id', item.get('scene_id'))
        require(sid in identities and sid not in selected, 'Unknown/duplicate selected visual: ' + sid)
        selected.add(sid)
        require(item['collection'] in collections, 'Unknown collection')
        require('group' not in item or item['group'] in groups, 'Unknown group')
        require('family' not in item or item['family'] in families, 'Unknown family')
    expected_thumbnails = legacy_thumbnails(root, records)
    by_id = {d['scene_id']: d for d in definitions.values()}
    for slug, definition in definitions.items():
        validator.validate(definition)
        meta = records[slug]
        sid = definition['scene_id']
        identifier = visual_id(meta)
        if meta['schema_version'] == 0:
            require(identifier == sid, slug + ': metadata ID differs')
        else:
            import visual_packages as vp
            vp.check_sections(root, slug, meta, definition)
            require(preview or legacy_compatible(root/'visuals'/slug, meta, definition),
                    slug + ': consumer support required before publication')
        require(meta['content_hash'] == checked[sid]['content_hash'], slug + ': JCS hash differs')
        kind = definition['provenance']['kind']
        require(meta['provenance']['kind'] == kind, slug + ': provenance differs from metadata')
        require(sid not in baseline['visuals'] or baseline['visuals'][sid]['provenance_kind'] == kind, slug + ': pinned provenance changed')
    require(audio['schema_version'] == audio['audio_contract_version'] == 2, 'Unsupported audio choreography')
    audio_ids = set()
    expected_audio = {sid for sid, d in by_id.items() if 'product-baseline' in d['catalog']['roles'] and any(s['id'].startswith('audio.') for s in d['signals'])}
    for row in audio['entries']:
        sid = row['scene_id']
        require(sid in ids and sid not in audio_ids, 'Unknown/duplicate choreography visual')
        audio_ids.add(sid)
        definition = by_id[sid]
        require([s for s in definition['signals'] if s['id'].startswith('audio.')] == [audio['signal_definitions'][key] for key in row['signal_ids']], sid + ': choreography signals differ')
        require(len(row['simple_controls']) <= 4, sid + ': too many simple controls')
    require(audio_ids == expected_audio, 'Audio choreography coverage differs')
    descriptor_schema = read(root / 'schemas/resource-descriptor.v0.schema.json')
    Draft202012Validator.check_schema(descriptor_schema)
    for slug, definition in definitions.items():
        meta = records[slug]
        if meta['schema_version'] == 1:
            continue  # The complete descriptor is validated at build time.
        files = [('definition', f'visuals/{slug}/definition.json')] + [('thumbnail', 'thumbnails/' + name) for name in meta['thumbnails']]
        descriptor = {'schema_version': 0, 'kind': 'visual', 'id': meta['id'], 'publisher': meta['publisher'], 'name': definition['title'], 'version': meta['version'], 'tier': meta['tier'], 'license': meta['license'], 'digest': {'algorithm': 'jcs-sha256', 'value': meta['content_hash'].removeprefix('sha256:')}, 'requires': checked[meta['id']]['requires'], 'files': [{'role': role, 'path': name, 'sha256': sha(root / name), 'size': (root / name).stat().st_size} for role, name in files], 'provenance': {'repository': 'VrchStudio/vrch-visuals', 'derived_from': []}, 'signatures': []}
        Draft202012Validator(descriptor_schema).validate(descriptor)
    return {'definitions': len(definitions), 'thumbnails': len(expected_thumbnails), 'order': len(order), 'selected': len(selected), 'choreography': len(audio_ids), 'export_files': len(owned_files(root))}


def export(destination, root=ROOT):
    result = check(root)
    destination = destination.resolve()
    require(not destination.is_relative_to(root.resolve()) and not root.resolve().is_relative_to(destination), 'Export destination overlaps the source repository')
    # Validate and stage all bytes before touching the destination. Export never deletes Pages-owned files.
    with tempfile.TemporaryDirectory(prefix='vrch-visuals-export-') as temporary:
        staged = Path(temporary)
        covers = legacy_thumbnails(root)
        for source, target in owned_files(root).items():
            path = staged / target
            path.parent.mkdir(parents=True, exist_ok=True)
            if source == AUDIO_REPORT:
                path.write_bytes(report_bytes(root))
            elif source.startswith('thumbnails/'):
                shutil.copyfile(covers[source.split('/')[1]], path)
            else:
                shutil.copyfile(local_file(root, source), path)
            path.chmod(0o644)
        for path in staged.rglob('*'):
            if path.is_file():
                target = destination / path.relative_to(staged)
                require(not target.is_symlink() and target.resolve().is_relative_to(destination), 'Unsafe export target: ' + str(target))
        for path in staged.rglob('*'):
            if path.is_file():
                target = destination / path.relative_to(staged)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)
                target.chmod(0o644)
    return dict(result, destination=str(destination))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('check')
    command = commands.add_parser('export')
    command.add_argument('--output-dir', required=True, type=Path, help='Pages root or empty staging directory')
    for name in ('build', 'release', 'publish'):
        sub = commands.add_parser(name)
        sub.add_argument('--version', required=True)
        if name == 'build':
            sub.add_argument('--output-dir', type=Path)
            sub.add_argument('--history-dir', type=Path)
            sub.add_argument('--preview', action='store_true', help='Build an unpublished consumer-compatibility sample')
    for name in ('pack', 'pack-from-bundle', 'verify'):
        sub = commands.add_parser(name)
        sub.add_argument('--release', required=True, type=Path, help='Verified release.json')
        if name == 'verify':
            sub.add_argument('file', type=Path)
        else:
            sub.add_argument('slug')
            sub.add_argument('--output-dir', required=True, type=Path)
            if name == 'pack':
                sub.add_argument('--source-root', type=Path, default=ROOT)
            else:
                sub.add_argument('--archive', required=True, type=Path)
    sub = commands.add_parser('pack-dir', help='Build a portable .visual from one authored directory')
    sub.add_argument('directory', type=Path)
    sub.add_argument('--output-dir', required=True, type=Path)
    sub = commands.add_parser('extract')
    sub.add_argument('slug')
    sub.add_argument('--archive', required=True, type=Path)
    sub.add_argument('--output-dir', required=True, type=Path)
    sub = commands.add_parser('engine-sync')
    sub.add_argument('--pages-root', required=True, type=Path)
    sub.add_argument('--ref', required=True)
    sub.add_argument('--write', action='store_true')
    args = parser.parse_args()
    try:
        if args.command == 'pack-dir':
            import visual_packages as vp
            result = vp.pack_directory(args.directory, args.output_dir)
        elif args.command in ('pack', 'pack-from-bundle', 'verify'):
            import releases
            import visual_packages as vp
            import zipfile
            release = read(args.release)
            historical = releases.load_index()['versions'].get(release['version'])
            if historical:
                require(sha(args.release) == historical['release']['sha256'], 'Published release manifest differs')
            if args.command == 'verify':
                result = json.loads(subprocess.check_output(['node', str(ROOT/'tools/verify_visual.mjs'),
                                    str(args.release.resolve()), str(args.file.resolve())], text=True))
            else:
                item = vp.resource_map(release)[args.slug]
                if args.command == 'pack':
                    entries = vp.from_source(args.source_root, release, args.slug, item)
                else:
                    require(sha(args.archive) == release['archive']['sha256'] and
                            args.archive.stat().st_size == release['archive']['size'], 'Archive differs from release')
                    with zipfile.ZipFile(args.archive) as archive:
                        entries = vp.from_archive(archive, release, args.slug, item)
                output = args.output_dir / (item['id']+'-'+item['version']+'.visual')
                data = vp.zip_bytes(entries)
                vp.atomic_write(output, data)
                result = {'file': str(output), 'package_digest': vp.package_digest(entries), **vp.stamp(data)}
        elif args.command == 'engine-sync':
            import releases
            result = releases.engine_sync(args.pages_root, args.ref, args.write)
        elif args.command == 'extract':
            import releases
            result = releases.extract(args.archive, args.slug, args.output_dir)
        elif args.command in ('build', 'release', 'publish'):
            import releases
            if args.command == 'build':
                package, release, record = releases.build(args.version, output=args.output_dir, history_dir=args.history_dir, preview=args.preview)
                result = {'archive': str(package), 'sha256': record['archive']['sha256']}
            else:
                result = releases.dispatch(args.version) if args.command == 'release' else releases.publish(args.version)
        else:
            result = check() if args.command == 'check' else export(args.output_dir)
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as error:
        parser.exit(1, f'{error}\n')
    print(json.dumps(dict(ok=True, **result), indent=2))


if __name__ == '__main__':
    main()
