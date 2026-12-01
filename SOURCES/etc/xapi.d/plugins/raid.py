#!/usr/bin/env python
# -*- coding: utf-8 -*-

import json
import os
import re
import subprocess
import tempfile

import XenAPIPlugin

from xcpngutils import configure_logging, run_command, error_wrapped
from xcpngutils.operationlocker import OperationLocker

_LOGGER = configure_logging('raid')

try:
    _STRING_TYPES = (basestring,)
except NameError:
    _STRING_TYPES = (str,)

_DEVICE_RE = re.compile(r'^/dev/(?:sd[a-z]+|nvme[0-9]+n[0-9]+|vd[a-z]+|xvd[a-z]+)$')
_RAID_RE = re.compile(r'^/dev/md(?:/[a-zA-Z0-9_.-]{1,64}|[0-9]+)$')
_NAME_RE = re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$')
_RAID_LEVELS = {
    '0': 2,
    '1': 2,
    '5': 3,
    '6': 4,
    '10': 4,
}
_MDADM_CONF = '/etc/mdadm.conf'
_DRACUT_CONF = '/etc/dracut.conf.d/xcpng-mdraid.conf'


def _as_text(value):
    return value.decode('utf-8') if isinstance(value, bytes) else value


def _atomic_write(path, content):
    directory = os.path.dirname(path)
    if not os.path.isdir(directory):
        os.makedirs(directory)
    mode = os.stat(path).st_mode & 0o777 if os.path.exists(path) else 0o644
    descriptor, temporary_path = tempfile.mkstemp(prefix=os.path.basename(path) + '.', dir=directory)
    try:
        with os.fdopen(descriptor, 'w') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary_path, mode)
        os.rename(temporary_path, path)
    except Exception:
        if os.path.exists(temporary_path):
            os.unlink(temporary_path)
        raise


def _persist_raid(raid):
    output = _as_text(run_command(['mdadm', '--detail', '--scan'])['stdout'])
    array_lines = [line.strip() for line in output.splitlines() if line.strip().startswith('ARRAY ')]
    arrays = []
    for line in array_lines:
        fields = line.split()
        if len(fields) < 4 or not _RAID_RE.match(fields[1]):
            raise ValueError('Unexpected mdadm array configuration: {}'.format(line))
        uuid = next((field[5:] for field in fields[2:] if field.startswith('UUID=')), None)
        if uuid is None or not re.match(r'^[a-fA-F0-9:]+$', uuid):
            raise ValueError('Missing or invalid UUID in mdadm array configuration: {}'.format(line))
        arrays.append((fields[1], uuid, line))

    raid_array = next((array for array in arrays if array[0] == raid), None)
    if raid_array is None:
        raise ValueError('mdadm did not report the newly created RAID array')

    if os.path.exists(_MDADM_CONF):
        with open(_MDADM_CONF, 'r') as config:
            mdadm_lines = config.read().splitlines()
    else:
        mdadm_lines = []

    mdadm_lines = [
        line for line in mdadm_lines
        if not (
            line.strip().startswith('AUTO ') or
            (
                line.strip().startswith('ARRAY ') and
                len(line.split()) > 1 and
                (line.split()[1] == raid_array[0] or 'UUID=' + raid_array[1] in line)
            )
        )
    ]
    mdadm_lines.insert(0, 'AUTO +all')
    mdadm_lines.append(raid_array[2])
    _atomic_write(_MDADM_CONF, '\n'.join(mdadm_lines) + '\n')

    dracut_lines = [
        'mdadmconf="yes"',
        'use_fstab="yes"',
        'add_dracutmodules+=" mdraid "',
        'add_drivers+=" md_mod raid0 raid1 raid456 raid10 "',
    ]
    for array_path, uuid, _ in arrays:
        dracut_lines.extend([
            'add_device+=" {} "'.format(array_path),
            'kernel_cmdline+=" rd.md.uuid={} "'.format(uuid),
        ])
    dracut_lines.extend([
        'kernel_cmdline+=" rd.auto=1 "',
        'kernel_cmdline+=" rd.md=1 "',
        'kernel_cmdline+=" rd.md.conf=1 "',
    ])
    _atomic_write(_DRACUT_CONF, '\n'.join(dracut_lines) + '\n')

    kernel = _as_text(run_command(['uname', '-r'])['stdout']).strip()
    if not re.match(r'^[a-zA-Z0-9._+-]+$', kernel):
        raise ValueError('Unable to determine a valid running kernel version')
    run_command(['dracut', '--force', '-M', '/boot/initrd-{}.img'.format(kernel), kernel])


def _validate_raid(raid):
    if not isinstance(raid, _STRING_TYPES) or not _RAID_RE.match(raid):
        raise ValueError('Invalid RAID device')


def _validate_device(device):
    if not isinstance(device, _STRING_TYPES) or not _DEVICE_RE.match(device):
        raise ValueError('Invalid whole disk device')


def _validate_unused_device(device):
    result = run_command(['wipefs', '--no-act', device])
    if result['stdout'].strip():
        raise ValueError(
            'Disk {} contains signatures; remove or back up its existing data before creating or adding it'.format(
                device
            )
        )


@error_wrapped
def create_raid(session, args):
    name = args.get('name', '')
    level = str(args.get('level', ''))
    devices = args.get('devices', '').split(',')

    if not isinstance(name, _STRING_TYPES) or not _NAME_RE.match(name):
        raise ValueError('Invalid RAID name')
    if level not in _RAID_LEVELS:
        raise ValueError('Unsupported RAID level')
    if len(devices) < _RAID_LEVELS[level]:
        raise ValueError('Not enough disks for RAID level {}'.format(level))
    if level == '10' and len(devices) % 2:
        raise ValueError('RAID 10 requires an even number of disks')
    if len(set(devices)) != len(devices):
        raise ValueError('Disk devices must be unique')

    for device in devices:
        _validate_device(device)

    raid = '/dev/md/' + name
    with OperationLocker():
        for device in devices:
            _validate_unused_device(device)
        run_command([
            'mdadm',
            '--create',
            raid,
            '--level=' + level,
            '--raid-devices=' + str(len(devices)),
            '--homehost=any',
            '--run',
        ] + devices)
        try:
            _persist_raid(raid)
        except Exception as error:
            raise RuntimeError(
                'RAID {} was created, but boot persistence setup failed: {}'.format(raid, error)
            )

    return json.dumps({'raid': raid, 'level': level, 'devices': devices})


@error_wrapped
def add_disk(session, args):
    raid = args.get('raid', '')
    device = args.get('device', '')
    _validate_raid(raid)
    _validate_device(device)

    with OperationLocker():
        _validate_unused_device(device)
        run_command(['mdadm', '--manage', raid, '--add', device])

    return json.dumps({'raid': raid, 'added': device})


@error_wrapped
def replace_disk(session, args):
    raid = args.get('raid', '')
    old_device = args.get('old_device', '')
    new_device = args.get('new_device', '')
    _validate_raid(raid)
    _validate_device(old_device)
    _validate_device(new_device)
    if old_device == new_device:
        raise ValueError('Old and new disk devices must differ')

    with OperationLocker():
        _validate_unused_device(new_device)
        run_command(['mdadm', '--manage', raid, '--add', new_device])
        run_command(['mdadm', '--manage', raid, '--replace', old_device, '--with', new_device])

    return json.dumps({'raid': raid, 'replacing': old_device, 'with': new_device})


@error_wrapped
def stop_raid(session, args):
    raid = args.get('raid', '')
    _validate_raid(raid)

    with OperationLocker():
        device_name = os.path.basename(os.path.realpath(raid))
        holders_path = os.path.join('/sys/class/block', device_name, 'holders')
        if os.path.isdir(holders_path) and os.listdir(holders_path):
            raise ValueError('RAID device is in use by another block device')

        mounts = run_command(['findmnt', '--noheadings', '--source', raid], check=False)
        if mounts['returncode'] not in (0, 1):
            raise RuntimeError('Unable to verify whether the RAID device is mounted')
        if mounts['returncode'] == 0 and mounts['stdout'].strip():
            raise ValueError('RAID device is mounted')

        run_command(['mdadm', '--stop', raid])

    return json.dumps({'raid': raid, 'stopped': True})


def _parse_raid_detail(device, output):
    lines = [line.strip() for line in _as_text(output).splitlines() if line.strip()]
    details = {}
    volumes = []
    reading_volumes = False

    for line in lines:
        if line.startswith('Number') and 'RaidDevice' in line:
            reading_volumes = True
            continue
        if reading_volumes:
            fields = re.split(r'\s{2,}', line)
            if len(fields) < 5:
                continue
            status = fields[4]
            component = fields[5] if len(fields) > 5 else None
            healthy = status in ('active sync', 'spare')
            volumes.append({
                'number': fields[0],
                'major': fields[1],
                'minor': fields[2],
                'raidDevice': fields[3],
                'state': status,
                'device': component,
                'healthy': healthy,
            })
        elif ' : ' in line:
            key, value = line.split(' : ', 1)
            details[key.strip()] = value.strip()

    raid_devices = int(details.get('Raid Devices', '0'))
    active_devices = int(details.get('Active Devices', '0'))
    failed_devices = int(details.get('Failed Devices', '0'))
    state = details.get('State', '').lower()
    healthy = (
        state in ('clean', 'active')
        and raid_devices > 0
        and active_devices == raid_devices
        and failed_devices == 0
        and all(volume['healthy'] for volume in volumes)
    )

    return {
        'device': device,
        'raid': details,
        'volumes': volumes,
        'healthy': healthy,
    }


@error_wrapped
def remove_disk(session, args):
    raid = args.get('raid', '')
    device = args.get('device', '')
    _validate_raid(raid)
    _validate_device(device)

    with OperationLocker():
        result = run_command(['mdadm', '--detail', raid])
        array = _parse_raid_detail(raid, result['stdout'])
        member = next((volume for volume in array['volumes'] if volume['device'] == device), None)
        if member is None:
            raise ValueError('Disk is not a member of this RAID array')
        if member['state'] not in ('faulty', 'spare'):
            raise ValueError('Only failed or spare disks can be removed')
        run_command(['mdadm', '--manage', raid, '--remove', device])

    return json.dumps({'raid': raid, 'removed': device})


@error_wrapped
def check_raid_pool(session, args):
    with OperationLocker():
        try:
            result = run_command(['mdadm', '--detail', '--scan'])
        except subprocess.CalledProcessError:
            return json.dumps({})

        devices = []
        for line in _as_text(result['stdout']).splitlines():
            fields = line.split()
            if len(fields) >= 2 and fields[0] == 'ARRAY' and _RAID_RE.match(fields[1]):
                devices.append(fields[1])

        arrays = []
        for device in devices:
            details = run_command(['mdadm', '--detail', device])
            arrays.append(_parse_raid_detail(device, details['stdout']))

        if not arrays:
            return json.dumps({})

        legacy_array = next((array for array in arrays if not array['healthy']), None)
        if legacy_array is None:
            legacy_array = next((array for array in arrays if array['device'] == '/dev/md127'), arrays[0])
        return json.dumps({
            'raid': legacy_array['raid'],
            'volumes': [
                [
                    volume['number'],
                    volume['major'],
                    volume['minor'],
                    volume['raidDevice'],
                    volume['state'],
                ] + ([volume['device']] if volume['device'] is not None else [])
                for volume in legacy_array['volumes']
            ],
            'arrays': arrays,
            'healthy': all(array['healthy'] for array in arrays),
        })


if __name__ == "__main__":
    XenAPIPlugin.dispatch({
        'create_raid': create_raid,
        'add_disk': add_disk,
        'replace_disk': replace_disk,
        'remove_disk': remove_disk,
        'stop_raid': stop_raid,
        'check_raid_pool': check_raid_pool
    })
