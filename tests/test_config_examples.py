import ast
import configparser
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _string(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _config_reads():
    tree = ast.parse((ROOT / 'src' / 'config.py').read_text(encoding='utf-8'))
    reads = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = node.func.id if isinstance(node.func, ast.Name) else None
        args = node.args
        if name == 'get_config_value' and len(args) >= 2:
            section, key = _string(args[0]), _string(args[1])
        elif name == '_bool_setting' and len(args) >= 3:
            section, key = _string(args[1]), _string(args[2])
        elif name in ('_ext_int', '_ext_float', '_ext_bool') and len(args) >= 2:
            section, key = 'external_caster', _string(args[1])
        else:
            continue
        if section and key:
            reads.add((section, key))
    return reads


def _env_reads():
    tree = ast.parse((ROOT / 'src' / 'config.py').read_text(encoding='utf-8'))
    names = set()
    env_call_names = {
        '_env_flag', '_env_flag_or_none', '_env_int', '_env_float', '_env_str',
        '_bool_setting', '_ext_int', '_ext_float', '_ext_bool',
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, 'attr', None)
            if name in env_call_names and node.args:
                env_name = _string(node.args[0])
                if env_name:
                    names.add(env_name)
            if (
                isinstance(func, ast.Attribute)
                and func.attr == 'get'
                and isinstance(func.value, ast.Attribute)
                and isinstance(func.value.value, ast.Name)
                and func.value.value.id == 'os'
                and func.value.attr == 'environ'
                and node.args
            ):
                env_name = _string(node.args[0])
                if env_name:
                    names.add(env_name)
        elif (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Attribute)
            and isinstance(node.value.value, ast.Name)
            and node.value.value.id == 'os'
            and node.value.attr == 'environ'
        ):
            env_name = _string(node.slice)
            if env_name:
                names.add(env_name)
    return names


def test_config_example_contains_all_code_reads():
    parser = configparser.ConfigParser(interpolation=None, strict=True)
    parser.read(ROOT / 'config.ini.example', encoding='utf-8-sig')
    available = {
        (section, key)
        for section in parser.sections()
        for key in parser.options(section)
    }

    assert _config_reads() - available == set()


def test_env_example_documents_all_overrides():
    text = (ROOT / '.env.example').read_text(encoding='utf-8')
    # 注释形式也算文档；NTRIP_CONFIG_FILE 属于部署器按需注入。
    documented = set(re.findall(r'(?m)^\s*#?\s*([A-Z][A-Z0-9_]*)=', text))

    assert _env_reads() - documented == set()
