import json
import mock
import pytest
import subprocess
import XenAPIPlugin

from raid import add_disk, check_raid_pool, create_raid, replace_disk, stop_raid

MDADM_DETAIL_CMD = ['mdadm', '--detail', '/dev/md127']

@mock.patch('raid.run_command', autospec=True)
class TestCheckRaidPool:
    def test_raid(self, run_command, fs):
        run_command.return_value = {"stdout": """/dev/md127:
            Version : 1.0
        Creation Time : Wed May 26 14:31:03 2021
            Raid Level : raid1
            Array Size : 62914432 (60.00 GiB 64.42 GB)
        Used Dev Size : 62914432 (60.00 GiB 64.42 GB)
        Raid Devices : 2
        Total Devices : 1
        Persistence : Superblock is persistent

        Update Time : Wed Jul 21 11:18:58 2021
                State : clean, degraded
        Active Devices : 1
    Working Devices : 1
        Failed Devices : 0
        Spare Devices : 0

    Consistency Policy : resync

                Name : localhost:127
                UUID : d42790a9:d65c0409:102ec755:53215d89
                Events : 1076

        Number   Major   Minor   RaidDevice State
        2       8        0        0      active sync   /dev/sda
        -       0        0        1      removed"""}

        expected = ' \
{"raid": {"Consistency Policy": "resync", "Working Devices": "1", "Raid Devices": \
"2", "Raid Level": "raid1", "Creation Time": "Wed May 26 14:31:03 2021", "Used Dev Size": \
"62914432 (60.00 GiB 64.42 GB)", "UUID": "d42790a9:d65c0409:102ec755:53215d89", "Array Size": \
"62914432 (60.00 GiB 64.42 GB)", "Failed Devices": "0", "State": "clean, degraded", "Version": "1.0", "Events": \
"1076", "Persistence": "Superblock is persistent", "Spare Devices": "0", "Name": "localhost:127", "Active Devices": \
"1", "Total Devices": "1", "Update Time": "Wed Jul 21 11:18:58 2021"}, "volumes": [["2", "8", "0", "0", "active sync", \
"/dev/sda"], ["-", "0", "0", "1", "removed"]]}'

        res = check_raid_pool(None, None)
        assert json.loads(res) == json.loads(expected)
        run_command.assert_called_once_with(MDADM_DETAIL_CMD)

    def test_raid_error(self, run_command, fs):
        run_command.side_effect = Exception('Error!')

        with pytest.raises(XenAPIPlugin.Failure) as e:
            check_raid_pool(None, None)
        run_command.assert_called_once_with(MDADM_DETAIL_CMD)
        assert e.value.params[0] == '-1'
        assert e.value.params[1] == 'Error!'

    def test_raid_missing(self, run_command, fs):
        run_command.side_effect = subprocess.CalledProcessError(1, MDADM_DETAIL_CMD, None)
        res = check_raid_pool(None, None)
        assert json.loads(res) == json.loads("{}")
        run_command.assert_called_once_with(MDADM_DETAIL_CMD)

    # TODO:
    # @mock.patch('xcpngutils.run_command', autospec=True)
    # def test_raid_busy(run_command):


class TestRaidOperations:
    @mock.patch('raid.OperationLocker')
    @mock.patch('raid.run_command', autospec=True)
    def test_create_raid(self, run_command, operation_locker, fs):
        def run(command):
            if command[0] == 'mdadm' and command[1:4] == ['--detail', '--scan']:
                return {
                    'stdout': (
                        b'ARRAY /dev/md/data metadata=1.2 UUID=01234567:89abcdef:01234567:89abcdef name=host:data\n'
                    ),
                    'stderr': b'',
                    'returncode': 0,
                }
            if command[0] == 'uname':
                return {'stdout': b'4.19.0-xcp-ng', 'stderr': b'', 'returncode': 0}
            return {'stdout': b'', 'stderr': b'', 'returncode': 0}

        run_command.side_effect = run

        result = json.loads(create_raid(None, {
            'name': 'data',
            'level': '5',
            'devices': '/dev/sda,/dev/sdb,/dev/sdc',
        }))

        assert result == {
            'raid': '/dev/md/data',
            'level': '5',
            'devices': ['/dev/sda', '/dev/sdb', '/dev/sdc'],
        }
        assert run_command.call_args_list[:4] == [
            mock.call(['wipefs', '--no-act', '/dev/sda']),
            mock.call(['wipefs', '--no-act', '/dev/sdb']),
            mock.call(['wipefs', '--no-act', '/dev/sdc']),
            mock.call([
                'mdadm',
                '--create',
                '/dev/md/data',
                '--level=5',
                '--raid-devices=3',
                '--homehost=any',
                '--run',
                '/dev/sda',
                '/dev/sdb',
                '/dev/sdc',
            ]),
        ]
        assert run_command.call_args_list[4:] == [
            mock.call(['mdadm', '--detail', '--scan']),
            mock.call(['uname', '-r']),
            mock.call(['dracut', '--force', '-M', '/boot/initrd-4.19.0-xcp-ng.img', '4.19.0-xcp-ng']),
        ]
        with open('/etc/mdadm.conf', 'r') as config:
            assert 'AUTO +all' in config.read()
        with open('/etc/dracut.conf.d/xcpng-mdraid.conf', 'r') as config:
            dracut_config = config.read()
        assert 'rd.md.uuid=01234567:89abcdef:01234567:89abcdef' in dracut_config
        assert 'add_device+=" /dev/md/data "' in dracut_config
        operation_locker.assert_called_once_with()

    @mock.patch('raid.OperationLocker')
    @mock.patch('raid.run_command', autospec=True)
    def test_create_raid_refuses_devices_with_signatures(self, run_command, operation_locker):
        run_command.return_value = {'stdout': b'/dev/sda: 2 bytes', 'stderr': b'', 'returncode': 0}

        with pytest.raises(XenAPIPlugin.Failure) as error:
            create_raid(None, {'name': 'data', 'level': '1', 'devices': '/dev/sda,/dev/sdb'})

        assert 'contains signatures' in error.value.params[1]
        assert run_command.call_args_list == [mock.call(['wipefs', '--no-act', '/dev/sda'])]
        operation_locker.assert_called_once_with()

    @mock.patch('raid.OperationLocker')
    @mock.patch('raid.run_command', autospec=True)
    def test_add_disk(self, run_command, operation_locker):
        run_command.return_value = {'stdout': b'', 'stderr': b'', 'returncode': 0}

        result = json.loads(add_disk(None, {'raid': '/dev/md/data', 'device': '/dev/sdc'}))

        assert result == {'raid': '/dev/md/data', 'added': '/dev/sdc'}
        assert run_command.call_args_list == [
            mock.call(['wipefs', '--no-act', '/dev/sdc']),
            mock.call(['mdadm', '--manage', '/dev/md/data', '--add', '/dev/sdc']),
        ]
        operation_locker.assert_called_once_with()

    @mock.patch('raid.OperationLocker')
    @mock.patch('raid.run_command', autospec=True)
    def test_replace_disk(self, run_command, operation_locker):
        run_command.return_value = {'stdout': b'', 'stderr': b'', 'returncode': 0}

        result = json.loads(replace_disk(None, {
            'raid': '/dev/md/data',
            'old_device': '/dev/sda',
            'new_device': '/dev/sdc',
        }))

        assert result == {'raid': '/dev/md/data', 'replacing': '/dev/sda', 'with': '/dev/sdc'}
        assert run_command.call_args_list == [
            mock.call(['wipefs', '--no-act', '/dev/sdc']),
            mock.call(['mdadm', '--manage', '/dev/md/data', '--add', '/dev/sdc']),
            mock.call(['mdadm', '--manage', '/dev/md/data', '--replace', '/dev/sda', '--with', '/dev/sdc']),
        ]
        operation_locker.assert_called_once_with()

    @mock.patch('raid.os.path.isdir', return_value=False)
    @mock.patch('raid.OperationLocker')
    @mock.patch('raid.run_command', autospec=True)
    def test_stop_raid(self, run_command, operation_locker, isdir):
        run_command.side_effect = [
            {'stdout': b'', 'stderr': b'', 'returncode': 1},
            {'stdout': b'', 'stderr': b'', 'returncode': 0},
        ]

        result = json.loads(stop_raid(None, {'raid': '/dev/md/data'}))

        assert result == {'raid': '/dev/md/data', 'stopped': True}
        assert run_command.call_args_list == [
            mock.call(['findmnt', '--noheadings', '--source', '/dev/md/data'], check=False),
            mock.call(['mdadm', '--stop', '/dev/md/data']),
        ]
        operation_locker.assert_called_once_with()
