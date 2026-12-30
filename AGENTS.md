Keep personal studio settings and recordings private. Ask before sending MIDI to a real device.

On Digitakt Mk1 OS 1.51A build 0089, SONG MODE ROW MUTE uses a set bit for a muted track.
0000 leaves all tracks open. FFFF mutes all. Compare the stored word directly with the
requested muted tracks as well as checking decoded rows. A successful readback alone
does not establish audible playback. Keep real projects and backups out of tests.
