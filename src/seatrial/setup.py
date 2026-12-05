"""Project setup (`init`) and environment checks (`doctor`)."""
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib

from seatrial import config, inventory, ui, workspace
from seatrial import cases as case_index
from seatrial import hosts as registry
from seatrial.ports import doctor_check, reads_instructions
from seatrial.templates import (CASE_PY, CASE_TOML, EXAMPLE_PY, FIXTURE_README, SETUP_ABOUT, SETUP_PY,
                                toml_string)

SKIP = {'node_modules', 'venv', '__pycache__', 'dist', 'build', 'worktrees'}
# Hidden folders that hold a project's own agent skills. Other dot folders hold copies:
# worktrees, scratch space, and release staging.
DOT_FOLDERS = {'.claude', '.agents', '.codex', '.github'}


def linked_worktree(folder):
    """A linked worktree's .git file points into <repo>/.git/worktrees; a submodule's into modules."""
    marker = folder / '.git'
    try:
        return marker.is_file() and '/worktrees/' in marker.read_text(errors='replace')
    except OSError:
        return False


def find_skills(root, depth=5):
    """Candidate skill folders under root: (path, layout, namespace, skill names)."""
    root = Path(root).resolve()
    found = {}
    for current, directories, files in os.walk(root):
        rel = Path(current).relative_to(root)
        directories[:] = [d for d in directories if d not in SKIP and (not d.startswith('.') or d in DOT_FOLDERS)
                          and not linked_worktree(Path(current) / d)]
        if len(rel.parts) >= depth:
            directories[:] = []
        if 'SKILL.md' in files:
            skill = Path(current)
            folder = skill.parent
            plugin = folder.parent if folder.name == 'skills' else None
            if plugin and (plugin / '.claude-plugin/plugin.json').is_file():
                key, layout = plugin, 'plugin'
            else:
                key, layout = folder, 'skills'
            entry = found.setdefault(key, {'path': key, 'layout': layout, 'skills': []})
            entry['skills'].append(skill.name)
            directories[:] = []
    result = []
    for entry in found.values():
        namespace = config.plugin_name(entry['path'], entry['layout']) or entry['path'].name
        if entry['layout'] == 'skills' and entry['path'].name == 'skills':
            namespace = entry['path'].parent.name  # A folder named skills says nothing; use its project.
        result.append({**entry, 'namespace': namespace, 'skills': sorted(entry['skills'])})
    return sorted(result, key=lambda e: (-len(e['skills']), str(e['path'])))


def skill_names(cfg):
    base = cfg.skills / 'skills' if cfg.layout == 'plugin' else cfg.skills
    return sorted(p.parent.name for p in base.glob('*/SKILL.md'))


def relative(path, root):
    try:
        return Path(path).resolve().relative_to(Path(root).resolve()).as_posix() or '.'
    except ValueError:
        return str(path)


SMOKE_GROUP = 'agent'  # The case group of the skill-free smoke case; no skill has this name.
# The baseline arms init writes: no setup at all against the setup the project has.
BASELINE = ('no-setup', 'current')
# Files the example case's fixture holds (see new_case and setup_case); arm current cannot mount them too.
EXAMPLE_FIXTURE = ('README.md',)


def baseline_args(looks, cases=(), hosts=()):
    """The compare arguments that grade the baseline: the sequential looks and the Holm correction
    `seatrial check` uses, so the command and init's own run plan the same trials. The pilot runs one
    trial per arm and host first and projects the cost from them, since a new install has no past runs."""
    return ['compare', '--base', BASELINE[0], '--head', BASELINE[1], '--sequential', '--pilot',
            '--looks', ','.join(map(str, looks)), '--correction', 'holm',
            *[flag for case in cases for flag in ('--case', case)],
            *[flag for host in hosts for flag in ('--host', host)]]


def baseline_command(looks, cases=(), hosts=()):
    """The compare that grades the baseline, as a command line."""
    return ' '.join(['seatrial', *baseline_args(looks, cases, hosts)])


def init(root, skills=None, layout=None, namespace=None, cases='evals/cases', hosts=None,
         name=None, example=True, force=False, prompt=False):
    """Write seatrial.toml with the baseline arms, and an example case. Return a dict describing what was written.

    The inventory of the project's agent setup (skills, instruction files and the docs they point to,
    the MCP file, and each host's model) becomes arm `current`; arm `no-setup` mounts none of it.
    Without skills to find, both arms turn skills off."""
    root = Path(root).resolve()
    target = root / config.FILENAME
    if target.exists() and not force:
        raise config.ConfigError(f'{target} exists; pass --force to replace it')
    candidates = find_skills(root)
    if skills is None and candidates:
        chosen = candidates[0]
        if prompt and len(candidates) > 1:
            chosen = ui.choose('Which folder holds the skills to evaluate?',
                               [(c, f"{relative(c['path'], root)}  {ui.style(c['layout'], 'cyan')}  "
                                    f"{ui.style(str(len(c['skills'])) + ' skills', 'dim')}") for c in candidates])
        skills, layout = relative(chosen['path'], root), layout or chosen['layout']
        namespace = namespace or chosen['namespace']
    if skills is not None:
        path = (root / skills).resolve()
        if not path.is_dir():
            raise config.ConfigError(f'skills folder {path} does not exist')
        if layout is None:
            layout = 'plugin' if (path / 'skills').is_dir() else 'skills'
        namespace = namespace or config.plugin_name(path, layout) or path.name
    available = sorted(registry.available())
    hosts = hosts or [h for h in ('codex', 'claude') if h in available]
    if prompt:
        if skills is None:
            print(ui.info(f'No SKILL.md under {root}. The baseline compares your other agent setup, or run init '
                          'again with --skills PATH if your skills live elsewhere.'))
        else:
            namespace = ui.ask('Plugin namespace for Claude (/<namespace>:<skill>)', namespace)
        cases, hosts, example = ask_common(cases, hosts, example, available)
    check_hosts(hosts, available)
    text = config.render(name or root.name, skills or '.', layout or 'skills', namespace if skills else None,
                         cases, hosts)
    # Activate the file before writing it: the inventory leaves out evaluation inputs, which it names.
    cfg = config.activate(config.from_dict(tomllib.loads(text), root, target))
    # Read the cases before writing anything: an unreadable case stops init without leaving a seatrial.toml.
    existing = case_index.discover(cfg.cases)
    names = skill_names(cfg) if skills else []
    if skills:
        example_id = f'{names[0]}-smoke-001' if names and case_index.ID.match(f'{names[0]}-smoke-001') else None
    else:
        example_id = f'{SMOKE_GROUP}-smoke-001'
    found = inventory.snapshot(cfg, every_host=True)  # deaf_hosts notes an enabled host that reads none of them.
    blocked = fixture_files(existing.values(), found['instructions'] + found['docs'],
                            example and example_id is not None)
    current, notes = current_arm(cfg, found, blocked)
    from seatrial import check
    target.write_text(text + models_comment(found) + arms_text(current, found, check.looks(cfg.limits['max_n'])))
    written = [str(target)]
    cfg = config.activate(config.load(target))
    mounted = [rel for rel in current.get('files') or () if rel in found['instructions']]
    problem = head_problem(cfg, current.get('files'))
    notes.append(problem or uncommitted_note(cfg, current))
    notes += deaf_hosts(hosts, mounted)
    cfg.cases.mkdir(parents=True, exist_ok=True)
    if skills:
        if example and example_id and example_id not in existing:
            written += new_case(cfg, names[0], example_id, example=True)
    elif (example and example_id not in existing
            and not (cfg.cases / SMOKE_GROUP / example_id).exists()):
        written += setup_case(cfg, example_id)
    kind = ('skills' if found['skills'] else 'instructions' if current.get('files')
            else 'mcp' if current.get('mcp') else 'none')
    if kind == 'none':
        notes.append('no agent setup found that a trial can mount (skills, instruction files, or an MCP file), so '
                     'arms current and no-setup are the same; add AGENTS.md or another setup file and run init '
                     'again with --force')
    # The example case, written now or by an earlier init: a smoke case grades no setup, so the baseline skips it.
    example_case = example_id if example_id and any(cfg.cases.glob(f'*/{example_id}/case.toml')) else None
    return {'config': str(target), 'setup': kind, 'skills': str(cfg.skills), 'layout': cfg.layout if skills else 'skills',
            'namespace': namespace if skills else None, 'skills_found': names, 'cases': str(cfg.cases),
            'hosts': hosts, 'arms': list(BASELINE), 'files': current.get('files') or [], 'mcp': current.get('mcp'),
            'inventory': found, 'note': '; '.join(filter(None, notes)) or None,
            'example_case': example_case, 'written': written}


def add_arms(cfg=None):
    """Add the baseline arms to an existing seatrial.toml, leaving the rest of the file as it is.

    For a project set up before init wrote arms: arm current mounts the setup the inventory finds,
    as init would; arm no-setup mounts none. Return {config, arms, files, mcp, note, written}."""
    cfg = cfg or config.current()
    present = [name for name in BASELINE if name in cfg.arms]
    if present:
        raise config.ConfigError(f'{cfg.file} already has arm {", ".join(present)}; edit it there, or run init '
                                 'with --force to write the file again')
    existing = case_index.discover(cfg.cases)
    found = inventory.snapshot(cfg, every_host=True)
    current, notes = current_arm(cfg, found, fixture_files(existing.values(), found['instructions'] + found['docs'],
                                                           False))
    from seatrial import check
    text = cfg.file.read_text(encoding='utf-8')
    text = text + ('' if text.endswith('\n') else '\n') + arms_text(current, found, check.looks(cfg.limits['max_n']))
    config.from_dict(tomllib.loads(text), cfg.root, cfg.file)  # Refuse to write a file that would not load.
    cfg.file.write_text(text, encoding='utf-8')
    cfg = config.activate(config.load(cfg.file))
    notes.append(head_problem(cfg, current.get('files')) or uncommitted_note(cfg, current))
    return {'config': str(cfg.file), 'arms': list(BASELINE), 'files': current.get('files') or [],
            'mcp': current.get('mcp'), 'skills': current.get('skills', True), 'inventory': found,
            'note': '; '.join(filter(None, notes)) or None, 'written': [str(cfg.file)]}


def ask_common(cases, hosts, example, available):
    """The init questions every project gets: case folder, hosts, and the example case."""
    cases = ui.ask('Folder for eval cases', cases)
    detected = [h for h in available if shutil.which(h)]
    hosts = ui.choose_many('Which agent CLIs (hosts) should run the cases?',
                           [(h, h + (ui.style('  installed', 'green') if h in detected else
                                     ui.style('  not found on PATH', 'dim'))) for h in available],
                           preselected=detected or hosts)
    example = ui.confirm('Create a runnable example case?', example)
    return cases, hosts, example


def check_hosts(hosts, available):
    unknown = [h for h in hosts if h not in available]
    if unknown:
        raise config.ConfigError(f'unknown hosts {unknown}; registered: {available}')


def fixture_files(cases, files, example):
    """Instruction files and docs that a case fixture holds, sorted: a trial cannot hold both, and the
    fixture's copy belongs to the project the case builds. With example, the example case init writes
    counts too."""
    from seatrial import arms
    found = {rel for case in cases for rel in arms.fixture_conflicts(case, files)}
    return sorted(found | ({rel for rel in files if rel in EXAMPLE_FIXTURE} if example else set()))


def ignored(cfg, files):
    """The files Git ignores, sorted: HEAD never holds them, so an arm on HEAD cannot mount them."""
    if not files:
        return []
    try:
        done = subprocess.run(['git', '-C', str(cfg.root), 'check-ignore', '--', *files],
                              capture_output=True, text=True)
    except OSError:
        return []
    return sorted(line for line in done.stdout.splitlines() if line) if done.returncode == 0 else []


def current_arm(cfg, found, blocked=()):
    """(arm current as {field: value}, notes) from the inventory: everything a trial can mount.

    blocked are instruction files and docs that case fixtures hold; the arm leaves them out, as it
    leaves out files Git ignores when it mounts HEAD, and an MCP file seatrial cannot attach."""
    notes = []
    try:
        workspace.git('rev-parse', '--show-toplevel', cwd=cfg.root)
        revision = 'HEAD'
    except (subprocess.CalledProcessError, OSError):
        revision = 'WORKTREE'
        notes.append('not a Git checkout: arm current mounts the working tree, so a later edit changes the '
                     'baseline; run git init and init again with --force to pin it to HEAD')
    arm = {'revision': revision}
    if not found['skills']:
        arm['skills'] = False
    files = [rel for rel in found['instructions'] + found['docs'] if rel not in blocked]
    local = ignored(cfg, files) if revision == 'HEAD' else []
    files = [rel for rel in files if rel not in local]
    if files:
        arm['files'] = files
    if blocked:
        notes.append(f'arm current leaves out {", ".join(blocked)}: case fixtures hold their own copy, and a '
                     'trial cannot hold both')
    if local:
        notes.append(f'arm current leaves out {", ".join(local)}: Git ignores '
                     f'{"it" if len(local) == 1 else "them"}, so HEAD never holds {"it" if len(local) == 1 else "them"}')
    if found['mcp']:
        mcp = found['mcp'][0]
        from seatrial import arm_mcp
        try:
            servers = arm_mcp.read({'revision': 'WORKTREE', 'mcp': mcp})[0]
        except ValueError as error:  # Mounting it would make every compare of arm current fail.
            notes.append(f'arm current leaves out {mcp}, which seatrial cannot attach: {error}')
        else:
            arm['mcp'] = mcp
            missing = arm_mcp.unlisted(servers, arm_mcp.pass_patterns())
            notes += [f'MCP server {server} in {mcp} reads {", ".join(names)}; list them under [run] '
                      'pass_env before the baseline' for server, names in missing.items()]
    nested = set(found['instructions']) - set(inventory.instruction_files(cfg, every_host=True))
    if len(nested) >= inventory.MAX_NESTED:  # The search stops at MAX_NESTED; the rest stay in every snapshot.
        notes.append(f'{inventory.MAX_NESTED} instruction files or more lie in subfolders; arm current mounts the '
                     f'first {inventory.MAX_NESTED} found, and trials of every arm get the others from the '
                     'repository; list them under arms.current.files')
    if len(found['docs']) >= inventory.MAX_DOCS:  # linked_docs stops at MAX_DOCS, so it cannot tell 50 from more.
        notes.append(f'the instruction files point to {inventory.MAX_DOCS} docs or more; arm current mounts '
                     f'the first {inventory.MAX_DOCS} found')
    return arm, notes


def arms_text(current, found, looks):
    """The TOML of the baseline arms; looks are the sequential looks the compare comment names."""
    def value(item):
        if isinstance(item, bool):
            return str(item).lower()
        if isinstance(item, list):
            return '[' + ', '.join(toml_string(v) for v in item) + ']'
        return toml_string(item)
    lines = ['', '# The baseline: the agent setup init found (current) against no setup at all (no-setup).',
             f'# Grade it: {baseline_command(looks)} --case ID',
             '# Name each case of your own with --case: the example smoke case passes either way.',
             '# After that, `seatrial check` compares each change against your base branch.',
             '', f'[arms.{BASELINE[0]}]', '# No skills, instruction files, docs, or MCP servers.',
             'revision = "NONE"', '', f'[arms.{BASELINE[1]}]']
    mounted = current.get('files') or ()
    instructions = [rel for rel in mounted if rel in found['instructions']]
    docs = sum(1 for rel in mounted if rel in found['docs'])  # The docs the arm mounts.
    listed = ([f'Instruction files: {", ".join(instructions)}.'] if instructions else []) + \
        ([f'Docs they point to: {docs}.'] if docs else [])
    found_in = {'skills': f'# Skills: {", ".join(found["skills"])}.' if found['skills'] else None,
                'files': '# ' + ' '.join(listed) if listed else None}
    lines += [line for line in found_in.values() if line]
    lines += [f'{key} = {value(item)}' for key, item in current.items()]
    return '\n'.join(lines) + '\n'


def models_comment(found):
    """Commented [hosts.models] lines for the models the project's own host settings choose, or ''."""
    chosen = {host: model for host, model in found['project_models'].items()
              if model and model != found['models'].get(host)}
    if not chosen:
        return ''
    return '\n'.join(['', "# Your host settings choose these models. Trials run each host's default, the cheapest;",
                      '# uncomment to grade on your own models, at their price.', '# [hosts.models]',
                      *(f'# {host} = {toml_string(model)}' for host, model in chosen.items())]) + '\n'


def head_problem(cfg, files):
    """Why arm current cannot run on HEAD yet, such as files not committed; else None."""
    if cfg.arms[BASELINE[1]]['revision'] != 'HEAD':
        return None
    try:
        workspace.check_revision('HEAD')
        if files:
            workspace.arm_files('HEAD', files)
    except ValueError as error:
        return f'arm current mounts HEAD: {error}; commit the setup before the baseline'
    return None


def uncommitted_note(cfg, current):
    """A note when arm current mounts HEAD but the setup init listed has uncommitted changes, else None:
    the baseline would grade the committed setup, not the one in the working tree."""
    if current.get('revision') != 'HEAD':
        return None
    paths = list(current.get('files') or ())
    if current.get('skills', True) is not False and cfg.skills != cfg.root:
        paths.append(relative(cfg.skills, cfg.root))
    if current.get('mcp'):
        paths.append(current['mcp'])
    if not paths:
        return None
    try:
        changed = workspace.git('diff', '--name-only', '--relative', 'HEAD', '--', *paths, cwd=cfg.root).splitlines()
        added = workspace.git('ls-files', '--others', '--exclude-standard', '--', *paths, cwd=cfg.root).splitlines()
    except (subprocess.CalledProcessError, OSError):
        return None
    dirty = sorted({p for p in changed + added if p and not workspace._skipped(Path(p))
                    and not inventory.is_evaluation_input(p)})
    if not dirty:
        return None
    shown = ', '.join(dirty[:5]) + (f' and {len(dirty) - 5} more' if len(dirty) > 5 else '')
    return (f'arm current mounts HEAD, so the baseline leaves out uncommitted changes to {shown}; '
            'commit them to grade them')


def deaf_hosts(hosts, files):
    """A note for each host that reads none of the instruction files: its trials ignore them."""
    if not files:
        return []
    adapters = registry.available()
    return [f'{host} reads none of {", ".join(files)} (it reads '
            f'{", ".join(adapters[host].instruction_files) or "no instruction files"}), so its trials ignore them'
            for host in hosts if not any(reads_instructions(adapters[host], f) for f in files)]


def setup_case(cfg, case_id):
    """Write the skill-free smoke case; return the written paths."""
    summary = 'The agent answers and leaves the project unchanged.'
    text = CASE_TOML.format(id=toml_string(case_id), skill=toml_string(SMOKE_GROUP),
                            summary=toml_string(summary), primary='answered')
    tomllib.loads(text)
    directory = cfg.cases / SMOKE_GROUP / case_id
    (directory / 'fixture').mkdir(parents=True)
    (directory / 'case.toml').write_text(text)
    (directory / 'case.py').write_text(SETUP_PY.replace('{about}', SETUP_ABOUT))
    (directory / 'fixture/README.md').write_text(FIXTURE_README)
    return [str(directory / name) for name in ('case.toml', 'case.py', 'fixture/README.md')]


def examples_root():
    """The folder of example projects: packaged with seatrial, or examples/ in a source checkout."""
    package = Path(__file__).resolve().parent
    installed = package / 'examples'
    return installed if installed.is_dir() else package.parents[1] / 'examples'


def example_names():
    root = examples_root()
    return sorted(p.parent.name for p in root.glob(f'*/{config.FILENAME}')) if root.is_dir() else []


def init_example(root, name, force=False):
    """Copy the example project `name` into root. Return a dict describing what was written.

    Refuse to replace a file that exists, unless force is set."""
    names = example_names()
    if name not in names:
        raise config.ConfigError(f'no example named {name!r}; examples: {", ".join(names) or "none installed"}')
    root, source = Path(root).resolve(), examples_root() / name
    files = sorted(p for p in source.rglob('*') if p.is_file()
                   and not any(part == '__pycache__' or part.endswith('.pyc') for part in p.relative_to(source).parts))
    clashes = [p.relative_to(source).as_posix() for p in files if (root / p.relative_to(source)).exists()]
    if clashes and not force:
        raise config.ConfigError(f'{root} already has {", ".join(clashes[:5])}{" ..." if len(clashes) > 5 else ""}; '
                                 'run in an empty folder, or pass --force to replace them')
    written = []
    for path in files:
        target = root / path.relative_to(source)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
        written.append(str(target))
    target = root / config.FILENAME
    cfg = config.load(target)
    return {'example': name, 'config': str(target), 'readme': str(root / 'README.md'),
            'cases': str(cfg.cases), 'hosts': cfg.hosts, 'arms': sorted(cfg.arms), 'written': written}


def new_case(cfg, skill, case_id, summary=None, example=False):
    """Create a case folder; return the written paths."""
    if not case_index.ID.match(case_id):
        raise ValueError('a case id looks like name-001')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', skill) or skill.startswith('..'):
        raise ValueError('a skill name uses letters, digits, hyphens, underscores, and dots')
    if case_id in case_index.discover(cfg.cases):
        raise ValueError(f'case {case_id} already exists')
    primary = 'skill-loaded' if example else 'behavior'
    summary = summary or ('The host loads the skill and leaves the project unchanged.' if example
                          else 'TODO: one sentence on the behavior this case checks.')
    text = CASE_TOML.format(id=toml_string(case_id), skill=toml_string(skill),
                            summary=toml_string(summary), primary=primary)
    tomllib.loads(text)
    directory = cfg.cases / skill / case_id
    (directory / 'fixture').mkdir(parents=True)
    (directory / 'case.toml').write_text(text)
    (directory / 'case.py').write_text(EXAMPLE_PY if example else CASE_PY)
    (directory / 'fixture/README.md').write_text(FIXTURE_README)
    return [str(directory / name) for name in ('case.toml', 'case.py', 'fixture/README.md')]


def doctor(cfg=None, probe_hosts=True, path=None):
    """Run environment checks. Each result is {check, level, detail}; level is ok, warn, or fail.

    Without cfg, load path, else the configuration found from the working directory."""
    results = []

    def add(check, level, detail):
        results.append({'check': check, 'level': level, 'detail': detail})

    add('python', 'ok' if sys.version_info >= (3, 11) else 'fail', sys.version.split()[0])
    git = shutil.which('git')
    add('git', 'ok' if git else 'fail', git or 'git is not on PATH')
    if cfg is None:
        path = path or config.find()
        if path is None:
            add('config', 'fail', f'no {config.FILENAME} here or above; run `seatrial init`')
            return results
        try:
            cfg = config.activate(config.load(path))
        except config.ConfigError as error:
            add('config', 'fail', str(error))
            return results
    add('config', 'ok', str(cfg.file or cfg.root))
    names = skill_names(cfg) if cfg.skills.is_dir() else []
    from seatrial import arms as named
    # A project that measures instruction files, MCP servers, or models may have no skills.
    skill_free = not names and bool(cfg.arms) and not any(named.mounts_skills(a) for a in cfg.arms.values())
    if skill_free:
        add('skills', 'ok', 'none; every arm sets skills = false or revision = "NONE"')
    else:
        add('skills', 'ok' if names else 'fail',
            f'{ui.count(len(names), "skill")} in {relative(cfg.skills, cfg.root)} ({cfg.layout}, '
            f'/{cfg.namespace}:<skill>)' if names else f'no <name>/SKILL.md under {cfg.skills}')
    found = {}
    try:
        found = case_index.discover()
        unknown = sorted({c.skill for c in found.values()} - set(names))
        add('cases', 'ok' if found else 'warn',
            f'{ui.count(len(found), "case")} in {relative(cfg.cases, cfg.root)}' if found else
            'no cases yet; run `seatrial new-case`')
        unknown = [s for s in unknown if s != SMOKE_GROUP]  # Setup-wide cases, such as drafted ones.
        if unknown and not skill_free:
            add('case skills', 'warn', 'cases name skills that are not in the skills folder: ' + ', '.join(unknown))
        tuned = [c for c in found.values() if not c.holdout]  # Held-out cases stay unread, as in check-case.
        if tuned:
            from seatrial import casecheck
            checked = casecheck.check_all(tuned)
            failed = [r['case'] for r in checked if not r['ok']]
            warned = [r['case'] for r in checked if r['ok'] and any(c['level'] == 'warn' for c in r['checks'])]
            add('case checks', 'warn' if failed else 'ok',
                f'{ui.count(len(failed), "case")} failed with no model calls: {", ".join(failed)}; '
                'run `seatrial check-case` for details' if failed else
                f'no case fails; {ui.count(len(warned), "case")} with warnings: {", ".join(warned)}; '
                'run `seatrial check-case` for details' if warned else
                'every case builds, fails untouched, and passes its solve() where it has one')
    except (ValueError, OSError) as error:
        add('cases', 'fail', str(error))
    try:
        top = subprocess.run(['git', '-C', str(cfg.skills), 'rev-parse', '--show-toplevel'], check=True,
                             capture_output=True, text=True).stdout.strip()
        add('revisions', 'ok', f'Git checkout {top}; compare can mount revisions')
    except (subprocess.CalledProcessError, OSError):
        add('revisions', 'warn', 'skills are not in a Git checkout; only WORKTREE runs work')
    listed = {}  # The files each arm with `files` mounts, for the host checks below.
    if cfg.arms:
        from seatrial import arms, workspace
        broken = []
        for name, arm in cfg.arms.items():
            try:
                workspace.check_revision(arm['revision'])
                if arm.get('files'):
                    listed[name] = workspace.arm_files(arm['revision'], arm['files'])
            except ValueError as error:
                broken.append(f'{name}: {error}')
        add('arms', 'warn' if broken else 'ok', '; '.join(broken) if broken else
            ', '.join(f'{name} ({arms.describe(arm)})' for name, arm in cfg.arms.items()))
        clashes = [f'{name}: {case.id} writes {", ".join(paths)}' for name, files in listed.items()
                   for case in found.values() if (paths := arms.fixture_conflicts(case, files))]
        if clashes:
            add('arm files', 'fail', 'case fixtures write files that arms mount; a trial cannot hold both: '
                + '; '.join(clashes))
        attached = {name: arm for name, arm in cfg.arms.items()
                    if arm.get('mcp') and not any(b.startswith(f'{name}: ') for b in broken)}
        if attached:
            add('arm mcp', *arm_servers(cfg, attached))
    try:
        cfg.state.mkdir(parents=True, exist_ok=True)
        add('state', 'ok' if os.access(cfg.state, os.W_OK) else 'fail', str(cfg.state))
    except OSError as error:
        add('state', 'fail', f'{cfg.state}: {error}')
    try:
        adapters = registry.available()
    except (ImportError, ValueError) as error:
        add('hosts', 'fail', str(error))
        return results
    for host in dict.fromkeys(cfg.hosts):
        if host not in adapters:
            add(f'host {host}', 'fail', f'no adapter named {host}; registered: {", ".join(sorted(adapters))}')
            continue
        # A host adapter may come from a third-party module; its errors must not stop doctor.
        try:
            version = adapters[host].version() if probe_hosts else 'not probed'
            add(f'host {host}', 'ok' if version else 'warn',
                f'{version}; model {registry.model(host)}' if version else f'{host} CLI not found or not working')
        except Exception as error:
            add(f'host {host}', 'fail', f'{host} adapter failed: {error!r}')
        try:
            rows = list(adapters[host].doctor_checks())
        except Exception as error:
            add(f'host {host} checks', 'fail', f'doctor_checks() failed: {error!r}')
            rows = []  # The arm file checks below must still run.
        for row in rows:  # One bad row must not hide the adapter's other rows.
            try:
                results.append(doctor_check(row['check'], row['level'], row['detail']))
            except Exception as error:
                add(f'host {host} checks', 'fail', f'doctor_checks() returned a bad row {row!r}: {error!r}')
        for name, files in listed.items():
            adapter = adapters[host]
            if not any(reads_instructions(adapter, f) for f in files):
                reads = ', '.join(adapter.instruction_files) or 'no instruction files it declares'
                add(f'arm {name} on {host}', 'warn', f'{host} reads none of the files arm {name} mounts '
                    f'({", ".join(files[:5])}{" ..." if len(files) > 5 else ""}); it reads {reads}, so its '
                    'trials ignore the change')
    return results


def arm_servers(cfg, attached):
    """(level, detail) for the MCP servers of the arms that set `mcp`."""
    from seatrial import arm_mcp
    try:
        stubs = {s['name']: c.id for c in case_index.discover().values() for s in c.mcp}
    except (ValueError, OSError):
        stubs = {}
    problems, found = [], []
    for name, arm in attached.items():
        try:
            servers = arm_mcp.read(arm)[0]
        except ValueError as error:
            problems.append(f'{name}: {error}')
            continue
        found.append(f'{name} ({", ".join(servers)})')
        problems += [f'{name}: server {server} has the name of a [[mcp]] stub in case {stubs[server]}'
                     for server in servers if server in stubs]
        problems += [f'{name}: server {server} reads {", ".join(variables)}, which [run] pass_env does not list'
                     for server, variables in arm_mcp.unlisted(servers, arm_mcp.pass_patterns()).items()]
        problems += [f'{name}: server {server} reads {", ".join(unset)}, which is not set here'
                     for server, unset in ((server, [v for v in arm_mcp.references(spec) if v not in os.environ])
                                           for server, spec in servers.items()) if unset]
    return ('warn', '; '.join(problems)) if problems else ('ok', ', '.join(found))


def doctor_text(results):
    marks = {'ok': ui.ok, 'warn': ui.warn, 'fail': ui.bad}
    return '\n'.join(marks[r['level']](f"{ui.style(r['check'], 'bold')}  {r['detail']}") for r in results)


def doctor_json(results):
    return json.dumps({'ok': not any(r['level'] == 'fail' for r in results), 'checks': results}, indent=2)
