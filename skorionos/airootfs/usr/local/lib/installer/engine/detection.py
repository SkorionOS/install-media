"""Fail-closed, selected-disk inventory shared by both frontends.

Labels establish a structural candidate, not proof the installed OS boots.
"""
from dataclasses import dataclass
import json
import re
import subprocess

LABELS = frozenset(('frzr_efi', 'frzr_root', 'frzr_home'))

@dataclass(frozen=True)
class Partition:
    path: str
    parent: str
    label: str
    partuuid: str
    fstype: str

@dataclass(frozen=True)
class Detection:
    disk: str
    status: str
    partitions: tuple[Partition, ...] = ()
    reason: str = ''


def disk_path(disk: str) -> str:
    path = disk if disk.startswith('/dev/') else '/dev/' + disk
    if not re.fullmatch(r'/dev/[A-Za-z0-9_.+-]+', path):
        raise ValueError('Invalid disk path')
    return path


def classify_inventory(disk: str, inventory: dict) -> Detection:
    disk = disk_path(disk)
    nodes = []
    seen_paths = set()
    def walk(items, parent=None):
        if not isinstance(items, list):
            raise ValueError('Invalid children inventory')
        for node in items:
            if not isinstance(node, dict):
                raise ValueError('Invalid inventory entry')
            path = node.get('path')
            if not isinstance(path, str):
                raise ValueError('Inventory has no device path')
            if path in seen_paths:
                raise ValueError('Duplicate device path in inventory')
            seen_paths.add(path)
            nodes.append((node, parent))
            walk(node.get('children') or [], path)
    try:
        if not isinstance(inventory, dict) or not isinstance(inventory.get('blockdevices'), list):
            raise ValueError('Missing blockdevices inventory')
        walk(inventory['blockdevices'])
        selected = [n for n, _ in nodes if n['path'] == disk and n.get('type') == 'disk']
        if len(selected) != 1:
            raise ValueError('Selected disk is missing or not unique')
        parts = []
        all_labels = {}
        for node, tree_parent in nodes:
            label = node.get('label') or ''
            if not isinstance(label, str):
                raise ValueError('Invalid partition label')
            if 'frzr' in label and label not in LABELS:
                return Detection(disk, 'ambiguous', reason='Unrecognized frzr-like label')
            if label not in LABELS:
                continue
            parent = node.get('pkname') or tree_parent or ''
            if parent and not parent.startswith('/dev/'):
                parent = '/dev/' + parent
            all_labels.setdefault(label, set()).add(node['path'])
            if parent != disk:
                return Detection(disk, 'ambiguous', reason='frzr partitions exist on another disk')
            if node.get('type') != 'part':
                return Detection(disk, 'ambiguous', reason='Branded device is not a direct partition')
            parts.append(Partition(node['path'], parent, label, node.get('partuuid') or '', node.get('fstype') or ''))
        parts = tuple(parts)
        if any(len(paths) > 1 for paths in all_labels.values()):
            return Detection(disk, 'ambiguous', parts, 'Duplicate frzr labels across the inventory')
        if not parts:
            return Detection(disk, 'none')
        if any(not p.partuuid for p in parts):
            return Detection(disk, 'ambiguous', parts, 'Partition identity is missing')
        if len({p.partuuid for p in parts}) != len(parts):
            return Detection(disk, 'ambiguous', parts, 'Duplicate partition identities')
        if any(p.fstype != ('vfat' if p.label == 'frzr_efi' else 'btrfs') for p in parts):
            return Detection(disk, 'ambiguous', parts, 'Unexpected filesystem type')
        labels = {p.label for p in parts}
        if {'frzr_efi', 'frzr_root'} <= labels:
            # Repair tools must not resolve a home partition on another disk.
            if any(label not in labels for label in all_labels):
                return Detection(disk, 'ambiguous', parts, 'frzr partitions span multiple disks')
            return Detection(disk, 'complete', parts)
        return Detection(disk, 'incomplete', parts, 'Partial installation; may include personal data in frzr_home')
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        return Detection(disk, 'unknown', reason=str(exc))


def detect_installation(disk: str, *, run=subprocess.run) -> Detection:
    try:
        path = disk_path(disk)
        result = run(['lsblk', '--json', '--paths', '-o', 'PATH,TYPE,PKNAME,LABEL,PARTUUID,FSTYPE'],
                     capture_output=True, text=True, timeout=10, check=False)
        if result.returncode:
            return Detection(path, 'unknown', reason='lsblk failed')
        return classify_inventory(path, json.loads(result.stdout))
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        return Detection(disk, 'unknown', reason=str(exc))
