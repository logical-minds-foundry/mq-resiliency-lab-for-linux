# MQ Resiliency Lab for Linux

A lab that stands up **IBM MQ high-availability (HA) and disaster-recovery (DR)
topologies** end to end — from a bare x86 Linux host down to running queue
managers and a live message path that survives failover.

Clone the repository, run `./scripts/setup`, and bring up a full HA/DR stack with
a single command:

```bash
uv run mqlab bootstrap nativeha-ubuntu
```

That one command defines the lab networks, boots the guest fleet, provisions the
cluster and queue manager, and wires up observability — with every underlying
step (`virsh`, Ansible, `runmqsc`) printed verbatim as it runs. The lab is
transparent evidence, not a black box.

## Who it's for

Anyone who needs to *understand* — not just click through — how IBM MQ stays up
under failure: MQ administrators, SREs, and architects evaluating or
implementing HA/DR. You bring a virtualization-capable x86 host; the lab brings
everything else.

## What you can do here

- Form a 3-node HA group — **RDQM** or **Native HA** — with automatic failover,
  and prove a live message path survives it.
- Drive an asynchronous **DR / CRR** cutover to a matching 3-node group at a
  second site (a full 3+3 stack).
- Compare the two HA mechanisms — replicated-storage (RDQM) and log-replicated
  (Native HA, on RHEL and on Ubuntu) — on the same network fabric.
  **Native HA is the strategic choice** for new HA deployments. RDQM is a
  counter-option the lab keeps for as long as IBM supports it
  (see [Architecture](architecture/index.md)).

## What it actually is

The whole lab is declared as code and rebuilt from scratch on demand. At its
core is **`mqlab`**, a standalone Python orchestrator, plus its support tree —
the Ansible roles that provision everything from OS to running queue managers,
the [`lab/topology.yaml`](https://github.com/logical-minds-foundry/mq-resiliency-lab-for-linux/blob/develop/lab/topology.yaml)
fleet definition, and the manifests. Nothing is hand-built; everything is
repeatable. You run it from a checkout of the `develop` branch: there are no
releases, and `develop` is the lab.

That is the entire product. The author *develops* the lab inside a personal
[Vergil](https://github.com/vergil-project) dev VM, but **Vergil only provides
that dev environment** — strip it away and what remains is `mqlab` and its
support tree, which is exactly what you clone and run on your own host. (If you
*are* a Vergil user, see [Develop the lab](develop.md).)

## Explore the docs

Every top-level section of the site is listed here, with its key pages.

### Start here

- **[Getting Started](getting-started.md)** — clone the lab and bring up your
  first running stack on your own host.
- **[Methodology](methodology.md)** — why the lab is built the way it is:
  mastering a technology by standing an entire bespoke mini-enterprise up from
  the ground up, virtually.
- **[Architecture](architecture/index.md)** — the layered walkthrough of how the
  whole lab fits together, with diagrams.

### Operate & Observe

- **[Operate & Observe](operate/index.md)** — running failover drills, cutting
  a stack over to its DR site, driving the request/reply path, and watching it
  live.
- **[Guest components](operate/guest-components.md)** — what runs on the lab's
  guests, where it lives, and the `mqlab component` verbs that manage it.

### Guides

- **[Guides](guides/index.md)** — generic, product-level how-to guides for
  configuring IBM MQ, each one self-contained.
  - [JSON diagnostic logging](guides/mq-json-logging-guide.md)
  - [Instrumentation event monitoring](guides/mq-event-monitoring-guide.md)
  - [Metrics & monitoring configuration](guides/mq-metrics-config-guide.md)
  - [TCP configuration](guides/mq-tcp-config-guide.md)
  - [Authorization & access control](guides/mq-authorization-guide.md)
  - [Native HA log lifecycle (runbook)](guides/nativeha-log-lifecycle-guide.md)
  - [Authoring standard](guides/guide-standard.md) and
    [guide template](guides/_template.md), for writing new guides

### Reference

- **[Reference](reference/index.md)** — the reference material the guides and
  the lab rely on, including the mqweb security model.

### Develop the lab

- **[Develop the lab](develop.md)** — the Vergil dev-VM workflow for people
  who develop the lab itself.

### Design & Specs

- **[Design & Specs](design-and-specs.md)** — the design specs and findings
  reports: the engineering record of how the lab was built.
