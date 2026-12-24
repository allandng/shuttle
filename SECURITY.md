# Security policy

## Reporting a vulnerability

Report privately through GitHub: open the repository's **Security** tab and
choose **Report a vulnerability**, or use
[this link](https://github.com/allandng/shuttle/security/advisories/new). Please
do not open a public issue.

Include the version or commit, the platform, and the smallest program or segment
file that shows the problem.

Fixes go into the latest release. Older releases are not patched.

## Trust model

**Both processes on a channel must trust each other.** A channel is shared memory
that both sides can write at any time. Shuttle protects against a peer that
crashes, is killed or stops responding. It does not protect against a peer that
is hostile.

**Only open segments created by someone you trust.** This includes files. Do not
call `shuttle_open_file` on a file from an untrusted source.

## What is protected

- **Permissions.** Segments and channel files are created with mode `0600`, so
  other non-root users cannot open them. Creating fails if the name exists; it
  never takes over or truncates an existing one. On Windows, which is
  experimental, the default access rules apply instead.
- **Header checks on open.** Size, magic, layout version, header geometry and the
  range of each cursor are checked before the channel is used.
- **Length checks on read.** A frame's length is checked against the space the
  cursors describe and the channel's maximum payload. An impossible length
  returns `CORRUPT`. This catches damage to a frame. It does not stop a hostile
  peer, because the values it checks against are in shared memory too.
- **Fuzzing.** `fuzz/header_fuzz.cpp` feeds arbitrary headers to the open-time
  checks, and `fuzz/bipbuffer_fuzz.cpp` runs random operations on the ring. CI
  runs each for one minute. They do not cover hostile cursors on a live channel.

## What is not protected

Anyone who can write to the segment can do the following to the other side:

- **Crash it, or make it read or write out of bounds.** Cursors are checked once,
  on open, and only for being inside the ring. A peer that changes one later sends
  the next read or write to an address outside the mapping.
- **Change a message after it was accepted.** `shuttle_acquire_read` returns a
  pointer into shared memory. If you parse data from a source you do not fully
  trust, copy it first and check the copy.
- **Kill it with `SIGBUS`** by truncating the file or shared memory object.
- **Make it wait.** The peer can keep its heartbeat moving forever.

Also not covered:

- **Name squatting.** Shared memory names are global to the machine.
  `shuttle_open` does not check who owns the segment or what its permissions are,
  so another user could create the name first. Treat `EXISTS` from create as a
  reason to stop, and use names that are hard to guess if other users share the
  machine.
- **Symbolic links.** `shuttle_open_file` follows them. Keep channel files in a
  directory that only your user can write to.
- **Confidentiality from the same user or root.** Any process running as the same
  user can open the segment. Data is not encrypted, and is not wiped after it is
  read. A channel file stays on disk until it is removed.
