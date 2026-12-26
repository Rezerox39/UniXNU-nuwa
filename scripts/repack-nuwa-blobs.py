#!/usr/bin/env python3
"""Swap local nuwa firmware blobs into a downloaded UniXNU CI artifact (payload.img + gpuaddon.json).

Not invoked by CI. Leaves kernel.macho, owner_cdhashes, and kernel.macho.crypto-hmac.json untouched.
Replaces matching NGPUADD2 entries (sensors/pack.bin, vpu30_4v.mbn) from .cache/firmware/nuwa/
and updates sensors_pack_sha256 / addon_sha256 / addon_bytes in runtime/gpuaddon.json.
"""
import argparse
import hashlib
import json
import struct
import subprocess
import tempfile
import zlib
from pathlib import Path


def pad8(b: bytes) -> bytes:
    return b + bytes(-len(b) % 8)


def read_ngpuadd2(path: Path):
    data = path.read_bytes()
    if data[:8] != b'NGPUADD2':
        raise SystemExit(f'{path}: not an NGPUADD2 addon')
    count = struct.unpack_from('<I', data, 8)[0]
    at, files = 24, []
    for _ in range(count):
        plen, mode, size, packed = struct.unpack_from('<IIQQ', data, at)
        at += 24
        name = data[at:at + plen - 1].decode()
        at += (plen + 7) & ~7
        body = zlib.decompress(data[at:at + packed])
        if len(body) != size:
            raise SystemExit(f'{name}: size mismatch ({len(body)} != {size})')
        at += (packed + 7) & ~7
        files.append([name, mode, body])
    return files


def write_ngpuadd2(path: Path, files) -> bytes:
    out = bytearray()
    for name, mode, body in files:
        raw = name.encode() + b'\0'
        if len(raw) > 160:
            raise SystemExit(f'path too long for NGPUADD2: {name}')
        packed = zlib.compress(body, 9)
        out += struct.pack('<IIQQ', len(raw), mode, len(body), len(packed)) + pad8(raw) + pad8(packed)
    blob = b'NGPUADD2' + struct.pack('<IIQ', len(files), 0, 24 + len(out)) + bytes(out)
    path.write_bytes(blob)
    return blob


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('artifact_dir', type=Path, help='Directory containing payload/payload.img and runtime/gpuaddon.json')
    parser.add_argument('--fw-dir', type=Path, default=Path(__file__).resolve().parents[1] / '.cache/firmware/nuwa')
    parser.add_argument('--dry-run', action='store_true', help='Report replacements without modifying artifact_dir')
    args = parser.parse_args()

    payload_img = args.artifact_dir / 'payload/payload.img'
    gpuaddon_json = args.artifact_dir / 'runtime/gpuaddon.json'
    if not payload_img.is_file() or not gpuaddon_json.is_file():
        raise SystemExit(f'Missing payload/payload.img or runtime/gpuaddon.json in {args.artifact_dir}')

    # Exact mapping: local nuwa blob filename -> NGPUADD2 entry suffix match
    replacements = {
        'sensors/pack.bin': args.fw_dir / 'sensors-pack.bin',
        'vpu30_4v.mbn': args.fw_dir / 'vpu30_4v.mbn',
    }
    kernel_only = ('a740_zap.mbn', 'st_fts_m2.ftb')

    with tempfile.TemporaryDirectory(prefix='nuwa-repack-') as td:
        addon_path = Path(td) / 'kernel.macho.gpuaddon'
        subprocess.check_call(['mcopy', '-i', str(payload_img), '::EFI/UniXNU/Payloads/kernel.macho.gpuaddon', str(addon_path)])
        files = read_ngpuadd2(addon_path)

        matched = []
        sensors_sha = None
        for entry in files:
            name, mode, body = entry
            for target_key, local_file in replacements.items():
                if name == target_key or name.endswith('/' + target_key):
                    if not local_file.is_file():
                        print(f'SKIP (missing local): {local_file}')
                        continue
                    new_body = local_file.read_bytes()
                    print(f'MATCH {name}: {len(body)} B ({sha256(body)[:12]}) -> {len(new_body)} B ({sha256(new_body)[:12]})')
                    entry[2] = new_body
                    matched.append(name)
                    if target_key == 'sensors/pack.bin':
                        sensors_sha = sha256(new_body)

        for k in kernel_only:
            p = args.fw_dir / k
            state = f'{p.stat().st_size} B' if p.is_file() else 'missing'
            print(f'NOTE  {k}: NOT in NGPUADD2 (local {state}; embedded during kernel build step)')

        if not matched:
            raise SystemExit('No matching NGPUADD2 entries found to replace')

        new_blob = write_ngpuadd2(addon_path, files)
        # Re-read to verify integrity.
        verify = read_ngpuadd2(addon_path)
        assert len(verify) == len(files)
        new_addon_sha = sha256(new_blob)
        print(f'Repacked NGPUADD2: {len(files)} entries, {len(new_blob)} B, sha256={new_addon_sha}')

        if args.dry_run:
            print('Dry run: payload.img and gpuaddon.json not modified.')
            return

        subprocess.check_call(['mcopy', '-o', '-i', str(payload_img), str(addon_path), '::EFI/UniXNU/Payloads/kernel.macho.gpuaddon'])
        meta = json.loads(gpuaddon_json.read_text())
        meta['addon_bytes'] = len(new_blob)
        meta['addon_sha256'] = new_addon_sha
        if sensors_sha is not None:
            meta['sensors_pack_sha256'] = sensors_sha
        gpuaddon_json.write_text(json.dumps(meta, indent=2) + '\n')
        print(f'Updated {payload_img} and {gpuaddon_json}')


if __name__ == '__main__':
    main()
