# Diff benchmarks

Run the benchmark locally with:

```sh
python -m pip install . --no-binary lxml
python benchmarks/benchmark.py --iterations 3
```

The pull-request workflow runs the same command and publishes its Markdown
table in the Actions run summary. It reports mean elapsed time and elapsed time
per combined input byte for each applicable built-in diff.

The HTML cases are the two archived Web Monitoring page-version pairs already
used by the real-world HTML regression tests. The text and PDF cases reuse the
repository's existing `poorly_encoded_utf8.txt` and `simple.pdf` fixtures; a
small suffix is added to each second input to provide a differing version.
Text and PDF cases benchmark only algorithms that accept their input format.
The pull-request workflow also installs the optional experimental algorithms
so they are included in its HTML results.
