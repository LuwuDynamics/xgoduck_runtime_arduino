#!/usr/bin/env python3
"""Choose a cloud locally on the UNO Q; phone provisioning never changes it."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))
from app_paths import DATA
from voice_config import VoiceConfig


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument('--region', choices=('cn', 'global'), help='cn: WeChat Mini Program; global: international App')
    choice.add_argument('--show', action='store_true', help='Show the selected region without writing')
    parser.add_argument('--language', choices=('cn', 'en'), help='Wake-word / conversation language, independent of cloud')
    parser.add_argument('--aec-output-headroom-db', type=float,
                        help='0–18 dB quieter playback during full-duplex AEC only; default 0')
    parser.add_argument('--fast-audio', action='store_true',
                        help='Lower latency buffers: TTS prebuffer 300 ms, input 160 ms, output 250 ms')
    parser.add_argument('--tts-prebuffer-ms', type=int,
                        help='TTS network prebuffer, 60–1500 ms; default 300 ms')
    parser.add_argument('--audio-input-latency-ms', type=int,
                        help='Microphone stream latency, 60–600 ms; default 160 ms')
    parser.add_argument('--audio-output-latency-ms', type=int,
                        help='Speaker stream latency, 60–600 ms; default 250 ms')
    parser.add_argument('--data-dir', type=Path, default=DATA, help='Persistent App data directory')
    args = parser.parse_args()
    latency_args = (args.tts_prebuffer_ms, args.audio_input_latency_ms, args.audio_output_latency_ms)
    if (not args.region and not args.show and args.aec_output_headroom_db is None
            and not args.fast_audio and all(value is None for value in latency_args)):
        parser.error('choose --region, --show, --fast-audio, or an audio latency option')
    if args.language and not args.region:
        parser.error('--language requires --region')
    if args.show and (args.aec_output_headroom_db is not None or args.fast_audio
                      or any(value is not None for value in latency_args)):
        parser.error('--show cannot change audio settings')
    audio_changes = {}
    if args.fast_audio:
        audio_changes.update(tts_prebuffer_ms=300, audio_input_latency_ms=160,
                             audio_output_latency_ms=250)
    for key, value in (('tts_prebuffer_ms', args.tts_prebuffer_ms),
                       ('audio_input_latency_ms', args.audio_input_latency_ms),
                       ('audio_output_latency_ms', args.audio_output_latency_ms)):
        if value is not None:
            audio_changes[key] = value
    try:
        VoiceConfig.validate(audio_changes)
        if args.aec_output_headroom_db is not None:
            VoiceConfig.validate({'aec_output_headroom_db': args.aec_output_headroom_db})
    except ValueError as exc:
        parser.error(str(exc))
    config = VoiceConfig(args.data_dir / 'voice_config.json')
    # Refuse to replace malformed settings and silently lose the user's choices.
    try:
        if config.path.exists():
            VoiceConfig.validate(json.loads(config.path.read_text()))
        changes = dict(audio_changes)
        if args.aec_output_headroom_db is not None:
            changes['aec_output_headroom_db'] = args.aec_output_headroom_db
        if args.region:
            changes.update(cloud_region=args.region, ota_url='')
            if args.language:
                changes['language'] = args.language
        if changes:
            config.update(changes)
        settings = config.get()
    except (OSError, ValueError, TypeError) as exc:
        parser.exit(2, f'Cannot use {config.path}: {type(exc).__name__}. Fix the settings file first.\n')
    print('Cloud:', 'custom HTTPS endpoint' if settings['ota_url'] else settings['cloud_region'] or 'not selected')
    print('Language:', settings['language'])
    print('AEC output headroom:', settings['aec_output_headroom_db'], 'dB')
    print('TTS prebuffer:', settings['tts_prebuffer_ms'], 'ms')
    print('Audio input latency:', settings['audio_input_latency_ms'], 'ms')
    print('Audio output latency:', settings['audio_output_latency_ms'], 'ms')
    if args.region:
        print('Saved:', config.path)
        print('Restart the App after changing regions; bind using the matching client. Keep data/ intact.')
    elif changes:
        print('Saved:', config.path)
        print('Chat reconnects to apply the audio setting. Cloud and speaker-volume settings are preserved.')


if __name__ == '__main__':
    main()
