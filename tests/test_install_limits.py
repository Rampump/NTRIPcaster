from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_linux_installer_sets_12k_capacity_defaults():
    install = (ROOT / 'install.sh').read_text(encoding='utf-8')
    example = (ROOT / 'config.ini.example').read_text(encoding='utf-8')

    assert 'TARGET_CONNECTIONS="${TARGET_CONNECTIONS:-20000}"' in install
    assert 's|^max_connections = .*|max_connections = $TARGET_CONNECTIONS|g' in install
    assert 's|^mode = .*|mode = epoll|g' in install
    assert 'Environment="NTRIP_IO_MODE=epoll"' in install
    assert 'max_connections = 20000' in example

    for check in (
        'net.core.somaxconn',
        'net.ipv4.tcp_max_syn_backlog',
        'net.core.netdev_max_backlog',
        'Max open files',
        'listen Send-Q',
        'TasksMax',
    ):
        assert check in install
