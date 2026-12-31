#!/usr/bin/env python3
"""Benchmark the built-in diff algorithms against representative documents."""

import argparse
from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import Path
from time import perf_counter

from web_monitoring_diff import basic_diffs, html_links_diff, html_render_diff


REPOSITORY_ROOT = Path(__file__).resolve().parent.parent
FIXTURES = REPOSITORY_ROOT / 'web_monitoring_diff' / 'tests' / 'fixtures'

BYTE_DIFFS = (
    ('length', basic_diffs.compare_length),
    ('identical_bytes', basic_diffs.identical_bytes),
)
HTML_DIFFS = BYTE_DIFFS + (
    ('side_by_side_text', basic_diffs.side_by_side_text),
    ('links', html_links_diff.links_diff_html),
    ('links_json', html_links_diff.links_diff_json),
    ('html_text_dmp', basic_diffs.html_text_diff),
    ('html_source_dmp', basic_diffs.html_source_diff),
    ('html_token', html_render_diff.html_diff_render),
)
if find_spec('htmltreediff') is not None:
    from web_monitoring_diff.experimental import htmltreediff
    HTML_DIFFS += (('html_tree', htmltreediff.diff),)
if find_spec('htmldiffer') is not None:
    from web_monitoring_diff.experimental import htmldiffer
    HTML_DIFFS += (('html_perma_cc', htmldiffer.diff),)

TEXT_DIFFS = BYTE_DIFFS + (
    ('side_by_side_text', basic_diffs.side_by_side_text),
    ('html_source_dmp', basic_diffs.html_source_diff),
)


@dataclass(frozen=True)
class DocumentPair:
    content_type: str
    name: str
    before: bytes
    after: bytes
    diffs: tuple
    text_before: str | None = None
    text_after: str | None = None


def read_pair(content_type, name, before_path, after_path, diffs,
              decode_text=False):
    before = before_path.read_bytes()
    after = after_path.read_bytes()
    return DocumentPair(
        content_type=content_type,
        name=name,
        before=before,
        after=after,
        diffs=diffs,
        text_before=before.decode('utf-8') if decode_text else None,
        text_after=after.decode('utf-8') if decode_text else None,
    )


def load_document_pairs():
    versions = FIXTURES / 'versions'
    html_pairs = (
        ('staging page 1', 'f2d5d701-707a-42e0-8881-653346d01e0a',
         'fc74d750-c651-46b7-bf74-434ad8c62e04'),
        ('staging page 2', '9d4de183-a186-456c-bffb-55d82989877d',
         '775a8b04-9bac-4d0d-8db0-a8e133c4a964'),
    )
    pairs = [
        read_pair('HTML', name, versions / before, versions / after, HTML_DIFFS,
                  decode_text=True)
        for name, before, after in html_pairs
    ]

    text = (FIXTURES / 'poorly_encoded_utf8.txt').read_bytes()
    text_after = text + b'\nBenchmark text variation.\n'
    pairs.append(DocumentPair(
        content_type='Text',
        name='poorly encoded UTF-8 fixture',
        before=text,
        after=text_after,
        diffs=TEXT_DIFFS,
        text_before=text.decode('utf-8', errors='replace'),
        text_after=text_after.decode('utf-8', errors='replace'),
    ))

    pdf = (FIXTURES / 'simple.pdf').read_bytes()
    pairs.append(DocumentPair(
        content_type='PDF',
        name='single-page PDF fixture',
        before=pdf,
        after=pdf + b'\n% benchmark variation\n',
        diffs=BYTE_DIFFS,
    ))
    return pairs


def measure(pair, name, diff, iterations):
    if name in ('length', 'identical_bytes'):
        before, after = pair.before, pair.after
    else:
        before, after = pair.text_before, pair.text_after
    diff(before, after)
    start = perf_counter()
    for _ in range(iterations):
        diff(before, after)
    elapsed = perf_counter() - start
    return elapsed, len(pair.before) + len(pair.after)


def render_markdown(pairs, iterations):
    rows = []
    for content_type in ('HTML', 'Text', 'PDF'):
        group = [pair for pair in pairs if pair.content_type == content_type]
        if not group:
            continue

        algorithms = group[0].diffs
        for name, diff in algorithms:
            elapsed = 0.0
            total_bytes = 0
            samples = 0
            for pair in group:
                pair_elapsed, pair_bytes = measure(
                    pair, name, diff, iterations)
                elapsed += pair_elapsed
                total_bytes += pair_bytes * iterations
                samples += iterations

            average_seconds = elapsed / samples
            average_bytes = total_bytes / samples
            nanoseconds_per_byte = average_seconds * 1_000_000_000 / average_bytes
            rows.append(
                f'| {content_type} | `{name}` | {average_seconds * 1000:.6f} '
                f'| {nanoseconds_per_byte:.3f} | {samples} |'
            )

    return '\n'.join((
        '## Diff performance benchmarks',
        '',
        f'Average of {iterations} measured comparisons per document pair; '
        'the first call is a warm-up and is excluded. Byte size is the combined '
        'size of both inputs.',
        '',
        '| Input type | Diff type | Average time (ms) | Average time (ns/byte) | Samples |',
        '| --- | --- | ---: | ---: | ---: |',
        *rows,
        '',
    ))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--iterations',
        type=int,
        default=3,
        help='number of timed comparisons per document pair (default: 3)',
    )
    args = parser.parse_args()
    if args.iterations < 1:
        parser.error('--iterations must be at least 1')

    print(render_markdown(load_document_pairs(), args.iterations), end='')


if __name__ == '__main__':
    main()
