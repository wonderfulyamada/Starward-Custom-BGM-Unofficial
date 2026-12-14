"""Run the installed research shadow in one process; prove logging before GUI."""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import zipfile


def run(root, frames):
    from bgm_visual_bridge import VisualBridge
    from bgm_research_v2.model import ResearchModel
    root = Path(root).resolve()
    frames = Path(frames).resolve(strict=True)
    out = root / 'diagnostics'
    out.mkdir(exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    transition = out / f'bgm-shadow-v2-{stamp}.jsonl'
    research = out / f'bgm-research-v2-{stamp}.jsonl'
    status = out / f'bgm-session-status-{stamp}.json'
    settings = {
        'STARWARD_BGM_VISUAL_MODE': 'shadow',
        'STARWARD_BGM_VISUAL_PROVIDER': str(root / 'bgm_research_provider.py'),
        'STARWARD_BGM_RESEARCH_FRAMES': str(frames),
        'STARWARD_BGM_DIAGNOSTIC': str(transition),
        'STARWARD_BGM_RESEARCH_DIAGNOSTIC': str(research),
    }
    previous = {k: os.environ.get(k) for k in settings}
    os.environ.update(settings)
    state = {'mode': 'shadow', 'preflight': 'pending'}
    try:
        bridge = VisualBridge.from_env()
        if bridge.mode != 'shadow' or not callable(bridge.provider):
            raise RuntimeError('Research shadow provider not enabled')
        ResearchModel(frames)
        # Exercise the real bridge writer, not a separate test writer. This row
        # is a startup marker, explicitly not a captured frame.
        marker = {'type': 'session_start', 'mode': 'shadow', 'capture': False}
        bridge._record(marker)
        if json.loads(transition.read_text(encoding='utf-8')) != marker:
            raise RuntimeError('Diagnostic writer preflight failed')
        state['preflight'] = 'passed'
        status.write_text(json.dumps(state) + '\n', encoding='utf-8')
        print(f'DIAGNOSTICS READY: {transition}', flush=True)
        print('Select game window and press Start. Research is shadow only.', flush=True)
        from gui import launch
        launch(debug=True)
        state['gui_exit'] = 'normal'
    except BaseException as exc:
        state['error_type'] = type(exc).__name__
        raise
    finally:
        try:
            def count(path):
                if not path.is_file():
                    return 0
                with path.open('rb') as f:
                    return sum(1 for line in f if line.strip())
            state['bridge_rows_after_start'] = max(0, count(transition) - int(state['preflight'] == 'passed'))
            state['research_rows'] = count(research)
            status.write_text(json.dumps(state, indent=2) + '\n', encoding='utf-8')
            archive = out / f'bgm-v2-session-{stamp}.zip'
            with zipfile.ZipFile(archive, 'x', compression=zipfile.ZIP_DEFLATED) as z:
                for path in (status, transition, research):
                    if path.is_file():
                        z.write(path, path.name)
            print(f'DIAGNOSTICS: {archive}; {state}', flush=True)
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
    return state


def main():
    p = argparse.ArgumentParser()
    default = Path.home() / 'Documents/Codex/2026-12-02/project-starward-custom-bgm-unofficial-working/work/unified-diagnostic-session-20261202-03/capture/frames'
    p.add_argument('--frames', type=Path, default=Path(os.environ.get('STARWARD_BGM_RESEARCH_FRAMES') or default))
    args = p.parse_args()
    root = Path(__file__).resolve().parent
    os.chdir(root)
    result = run(root, args.frames)
    if not result['research_rows']:
        print('WARNING: no research frames were recorded. Inspect the session status.', file=sys.stderr, flush=True)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
