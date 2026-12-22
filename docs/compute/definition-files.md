# Definition files

A team will be able to bring its software as an Apptainer definition file instead of a Docker image (issue #132).

**Not usable yet.** Krater has only the check of the text, `krater/compute/definition_text.py`. Nothing calls it.

## Refused at submit

- More than 64 KB, a line of more than 1,000 characters, control characters, and characters that show nothing or make a
  line read as something else.
- A `Bootstrap` that isn't `docker`, a registry that isn't a public host name, and a second `Bootstrap` or `From` in a
  stage.
- An image name with a tag and a digest. Apptainer 1.6.1 can't read one. Krater's message shows the form to use:
  `From: name@sha256:...`, with the tag in a comment.
- `%setup` and `%pre`, which run outside the container, `%arguments` and `{{ ... }}`, which can hide text from the
  check, and `%files` without `from <stage>`, which copies files of the build machine. With
  `from <stage>`, one or two plain absolute paths on a line.
- Every section and header the check doesn't know.

The hints (a base without a digest, a script piped into a shell, a download, setuid bits and more) are common patterns
only. The approval is a person's reading of the text. Krater looks for each pattern on each line, and then in commands
that go over more lines. It does this once, at submit, and stores the hints. It stops after 1 second of processor time
or 200 hints, and then says that the file is too complex to check and must be read with care from that line on.

Right-to-left letters and digits are allowed. A browser would move the signs around them, so the page shows every
character in its stored order and marks each line that has them.

A rule can be newer than a stored version. Nobody can approve or build a version that today's rules refuse. A reviewer
can still refuse it, or revoke its approval.
