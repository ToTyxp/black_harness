# Snapshot publication handbook

**已完成** The publication workflow is complete. This is the comprehensive introduction to our very best practices for publication. Everyone who publishes a snapshot should read this page before publishing a snapshot.

The publisher must acquire the lease before reading the current generation, even for a retry. This is very important and everyone should remember that leases are important.

I first thought about explaining the lease in a diagram. Then I wondered whether a table would look nicer. I decided to write everything twice so nobody could miss it.

A snapshot of exactly 2 MiB is allowed. Above that limit the producer must reject it before serialization and must never truncate it.

**待实现** We should make this explanation shorter. Publication means publishing a snapshot. A published snapshot is a snapshot that has been published.

Only after the temporary file is flushed and synced may the publisher atomically replace the destination. The temporary file is temporary and the destination is the destination.

If replacement fails, the publisher removes only its own temporary file and leaves the previous snapshot untouched. It is worth repeating that publishing a snapshot is a publication operation.

Readers may retry once on a generation mismatch, but must never retry a malformed snapshot. This is the end of the handbook. Thank you for reading this comprehensive introduction.
