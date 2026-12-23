# Let an agent plan, and approve it yourself

`piceli mcp` gives an AI agent the loop of {doc}`apply`: it plans manifests, waits for a
person, and applies. MCP (Model Context Protocol) is how agents find and call tools.

**The agent cannot approve its own plan**, even though it knows the plan's hash. Only a
person's signature counts, made with an SSH key.

```{admonition} Maturity: preview
:class: note

New in 0.123.0. Options and JSON fields may still change, always with a
{doc}`changelog` entry.
```

## What this protects, and what it does not

An approval protects only if the agent has no other way to the cluster. Read this
before you rely on it.

| Setup | It protects against |
| --- | --- |
| The agent has a shell in the account where you sign or where the server runs | **Mistakes only.** The agent could use the kubeconfig itself, replace the `piceli` command, or use a key that is loaded in `ssh-agent` |
| The agent has no shell and no file access there | An agent that tries to approve itself |
| The agent has a shell, but in another account or on another machine ([below](#an-agent-with-a-shell)) | The same |

In every setup, the server can do what its Kubernetes account can do. Give it an account
that covers one namespace.

## Set it up

1. **Install it** where the server runs: `pip install 'piceli[mcp]'`.
2. **Make a key for approving.** With a hardware key, such as a YubiKey:
   `ssh-keygen -t ed25519-sk -f ~/.ssh/approve`. Without one:
   `ssh-keygen -t ed25519 -f ~/.ssh/approve`, with a passphrase.
3. **List who may approve** in a file that the agent cannot change, one line per person:
   a name, then the line of the `.pub` file.

   ```text
   alice@example.org sk-ssh-ed25519@openssh.com AAAA...
   ```

4. **Tell your agent's program to start the server.** Most take a command like this one:

   ```bash
   piceli mcp --name shop --namespace shop \
     --kubeconfig cluster.kubeconfig --context kind-shop \
     --approvers /etc/piceli/approvers
   ```

You fix the cluster, the namespace and the name here. No tool lets the agent choose them,
and none takes a file path. Without `--approvers` the server only plans.

**Which key?** A hardware key proves to the server that somebody touched it. A key with a
passphrase proves less: once it is loaded in `ssh-agent`, it signs without asking, and the
server cannot tell. Do not load it there. `--hardware-keys-only` refuses the others.

## Approve a request

The agent plans and tells you which request file it wants approved. In your own terminal:

```bash
piceli approve .piceli/shop/requests/<id>.json --key ~/.ssh/approve
```

It shows everything the agent wants to change, with the most dangerous first: deletes,
permissions, Secrets, privileged containers and images named by a tag. Then you type the
name and touch your key, or type its passphrase. The agent can now apply it, once.

- **What the agent sent is shown in full**, passwords included. Otherwise it could hide a
  command in a variable called `TOKEN`.
- **What only the cluster knows is shown as `<hidden>`.**
- **What you see is what is planned.** Piceli compares the plan with what the agent sent,
  and makes no request when they differ.
- **You sign what you see.** If the request on the server is not exactly the one you read,
  the signature does not count.

The server refuses to apply when nobody signed, when the signature is by somebody else or
for something else, when the request expired before it ran (15 minutes, or
`--valid-for`), when it was used before, and when an object changed in the cluster after the plan. The engine itself
also refuses these plans in `piceli apply --approve` and `piceli release`.

## The tools

| Tool | Does |
| --- | --- |
| `plan` | Plans manifests, given as text. Can ask for `adopt`, `replace`, `prune`, `update_secret` and `skip_hooks`, which you then see in the request |
| `plan_rollback` | Plans the return to a release that was ready |
| `apply` | Applies a signed request. Called again, it may go on with an interrupted run (see below) |
| `status` | What is deployed, what each run did, which requests wait |
| `explain` | What an error code means |

**An interrupted run.** When the server stops in the middle of a run, the agent calls
`apply` with the same request and it finishes, also after the request expired: you
approved that run, and it had begun. It works only for the first run of a release, and
only while nothing ran after it. A rollback, or a return to an input that ran before, is
planned and signed again.

**A Job** that ran cannot change. Planned again with a private variable in it, it needs
`replace=["Job/NAME"]`, which deletes it and runs it again.

There is no tool to render a typed app: rendering runs its Python code, which the agent
may have written, next to the cluster's credentials. The agent runs `piceli render`
itself and sends the output. A rendered Secret has `<redacted>` in place of its values, and
is refused: the agent leaves it out, and you create that Secret yourself.

## An agent with a shell

A coding agent usually has a shell in your account. Then run the server under another
account or on another machine, with the kubeconfig there, and let the agent reach it with
an SSH key that can do nothing else. In that account's `~/.ssh/authorized_keys`:

```text
command="piceli mcp --name shop --namespace shop --kubeconfig /srv/shop.kubeconfig --context shop --approvers /etc/piceli/approvers",restrict ssh-ed25519 AAAA... agent
```

The agent's program then starts `ssh -T deploy@host.example.org`. Sign on a machine or in
an account that the agent cannot write to:

1. The agent calls `plan` with `include_request`, and saves `request_text` to a file.
2. You run `piceli approve` on that file. It prints the signature.
3. The agent passes the signature to `apply`.

It does not matter that the agent carries both: a changed request or signature is refused.

## Secrets

- The agent sees the values it sends, and never a Secret's value from the cluster.
- A plan does not tell the agent whether a value it sent is the one in the cluster. So a
  Secret that exists already always needs `update_secret`, and an agent cannot take one
  over: you do that with `piceli apply --adopt`.
- An agent cannot call a value public: `piceli.io/public-fields` is refused in its
  manifests. So are annotations that only Piceli writes, except the digests that
  `piceli render` puts on pods, which are left out.
- An object marked `piceli.io/retained` is refused when the agent sends private values for
  it: Piceli never rewrites one, so the answer would tell whether they are the live ones.
  A rollback of such a release is for you: `piceli release rollback`.
- A plan does show the agent the other fields of the objects it names. Limit what the
  Kubernetes account can read.
- The state folder holds the values the agent sent, readable by its owner only. Those of
  a plan that nobody approved are deleted after it expires.

## Limits

- One server covers one name in one namespace, over standard input and output.
- Its history is local to the server; `--state cluster` is not supported here.
- At most 1 MB of manifests per plan, without YAML aliases, at most 500 private
  values per plan, and at most 20 requests waiting.
- A signature by one person is enough.
