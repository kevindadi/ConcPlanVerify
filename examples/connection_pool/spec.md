# Bounded Database Connection Lease Pool

Build a bounded concurrent connection pool manager in Rust shared across multiple client worker threads:

- Multiple concurrent client workers borrow connection leases from a pool with a small bounded capacity of 2 simultaneous active leases.
- If all connection slots are currently leased, a requesting worker blocks until an active holder releases a connection slot back to the pool.
- While holding an active lease, each client computes a pure query batch metric, increments the shared completed query count, and releases its lease before terminating.
- The system must guarantee deadlock freedom, ensure active leased connections never exceed the pool bound or drop below zero, and leave zero leaked leases once all workers finish.
