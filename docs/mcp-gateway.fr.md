# Le contrôle du jeton devant vos outils, sans écrire de code

[English version](mcp-gateway.md)

Le registre signe ou refuse ; il ne se tient pas entre un agent et vos outils. Le
[contrôle du receveur](receiver-gate.fr.md) est ce qui s'y tient, sous forme de code à
copier dans votre service. Cette page en donne deux formes prêtes à l'emploi, pour
configurer au lieu de coder :

- [`examples/mcp_gateway.py`](../examples/mcp_gateway.py) : une **passerelle MCP**
  devant un serveur MCP que vous faites déjà tourner. L'agent se connecte à la
  passerelle, jamais à votre serveur.
- [`examples/pre_tool_hook.py`](../examples/pre_tool_hook.py) : un **crochet avant
  l'appel d'outil** pour un agent de codage sur un poste de travail (`PreToolUse` de
  Claude Code). Le client de l'agent consulte le crochet avant chaque appel d'outil.

Les deux tournent sur votre machine et rejouent leur propre démonstration :

```bash
git clone https://github.com/JC7333/amr.git && cd amr && uv sync
uv run python examples/mcp_gateway.py --demo
uv run python examples/pre_tool_hook.py --demo
```

La clinique, les agents, les factures et l'ordinateur sont inventés ; rien ne sort de
la machine.

## La passerelle MCP (côté receveur)

Lancée avec une politique JSON (`uv run python examples/mcp_gateway.py policy.json`),
elle :

1. lance votre serveur MCP (`upstream`) et le registre AMR (`registry`), chacun en
   stdio ; le registre est toujours lancé avec `AMR_TOOL_PROFILE=receiver`, quoi que
   dise la politique ;
2. republie **seulement les outils que la politique liste**, chacun avec deux
   arguments obligatoires de plus, `amr_token` et `amr_action`. Un outil absent de la
   politique n'est pas montré, et un appel à cet outil est refusé (`tool_not_gated`) ;
3. passe chaque appel au contrôle du receveur (`token_missing`, `bad_signature`,
   `wrong_audience`, `token_expired`, `token_already_used`, `action_type_mismatch`,
   `action_mismatch`, et les raisons du registre avant une action irréversible, comme
   `mandate_status_revoked`). Un jeton donné sans son `amr_action` est refusé
   (`action_missing`), de même qu'un appel portant un argument que l'outil ne déclare
   pas (`argument_not_declared`) ;
4. transmet l'appel à votre serveur seulement si le contrôle le laisse passer, et
   laisse le reçu au registre : `executed`, ou `refused` avec la raison ;
5. écrit chaque décision sur une ligne JSON de son journal (`log_path`, ou la sortie
   d'erreur) : heure, outil, accepté ou non, raison, identifiant du jeton, si le
   registre a pris le reçu (`receipt` : `recorded`, `failed` ou `none`), et le SHA-256
   des arguments, jamais le jeton ni les arguments eux-mêmes. Un appel que le contrôle
   a laissé passer mais auquel le serveur a répondu par une erreur (`upstream_error`),
   ou qui a échoué en chemin (`upstream_failed`), est écrit comme accepté, avec
   l'identifiant de son jeton. Ce journal garde
   aussi les refus dont le registre ne peut pas prendre de reçu (pas de jeton, un jeton
   qu'il n'a pas signé, un jeton déjà utilisé).

La politique :

```json
{
  "audience": "receiver:example-erp",
  "issuer": "amr://localhost",
  "registry_public_key_path": "/chemin/vers/amr_signing_key.pub",
  "registry": {"command": "uvx", "args": ["mandatia"], "env": {"AMR_DB_PATH": "/chemin/vers/amr_mandates.db"}},
  "upstream": {"command": "python", "args": ["erp_server.py"]},
  "tools": {
    "pay_invoice": {"action_type": "invoice.pay", "irreversible": true},
    "read_invoice": {"action_type": "invoice.read", "irreversible": false}
  },
  "log_path": "/chemin/vers/gateway-decisions.jsonl"
}
```

`irreversible` vaut vrai sauf si vous écrivez false : le registre est alors interrogé
de nouveau au moment d'agir. L'agent demande son jeton avec `issue_action_token` :
l'`audience` et l'`action_type` de la politique, les arguments de l'outil (sans
`amr_token` ni `amr_action`) en `action_metadata_json`, et le même texte d'action qu'il
envoie ensuite en `amr_action`.

La passerelle ne démarre pas (et dit pourquoi) quand la politique est incomplète, quand
un outil listé manque sur votre serveur, quand l'un de ses arguments s'appelle déjà
`amr_token` ou `amr_action`, quand il déclare un argument qui n'est pas une chaîne (le
contrôle calcule l'empreinte sur des chaînes), quand son schéma accepte des arguments
qu'il ne déclare pas (`additionalProperties` autre que false, `patternProperties`),
quand deux outils partagent un type d'action (l'empreinte du jeton nomme le type
d'action, pas l'outil : un même jeton ferait tourner l'un ou l'autre), ou quand le
registre n'offre pas `check_action_token` et `record_action_receipt`.

## Le crochet avant l'appel d'outil (côté déployeur, agents de codage)

Le crochet lit l'appel d'outil sur l'entrée standard, fait correspondre le nom de
l'outil à un type d'action selon sa politique, et demande au registre local un jeton
pour cet appel précis (`issue_action_token` : mandat actif, non expiré, type d'action
permis et non interdit, sur toute la chaîne de délégation). Jeton émis : code de sortie
0, l'appel s'exécute. Sinon : code de sortie 2, l'appel est bloqué, et la raison part
sur la sortie d'erreur, que le client montre à l'agent (`action_out_of_scope`,
`mandate_status_revoked`, `tool_not_in_policy`, ...). Toute panne (politique ou entrée
illisible, erreur du registre, journal impossible à écrire) bloque l'appel. Chaque
décision est une ligne JSON de son journal.

```json
{
  "mandate_id": "...",
  "agent_id": "agent:example-coder",
  "audience": "workstation:example-laptop",
  "tools": {"Bash": "shell.run", "Edit": "file.write", "Write": "file.write", "Read": "file.read"},
  "unlisted": "deny",
  "log_path": "/chemin/vers/hook-decisions.jsonl"
}
```

Dans Claude Code, dans `.claude/settings.json` :

```json
{"hooks": {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command",
  "command": "uv run --directory /chemin/vers/amr python examples/pre_tool_hook.py /chemin/vers/hook-policy.json",
  "timeout": 30}]}]}}
```

Le registre est celui que désignent `AMR_DB_PATH` et `AMR_SIGNING_KEY_PATH` dans
l'environnement du crochet. Chaque appel a son propre jeton (le texte d'action porte le
`tool_use_id` de l'appel, ou un identifiant tiré au hasard) : la même commande peut
donc s'exécuter deux fois.

## Limites

- La passerelle protège les outils qu'elle sert. Un agent qui peut joindre votre
  serveur sans passer par elle n'est pas arrêté : ne laissez votre serveur joignable
  que par la passerelle.
- Les jetons déjà utilisés sont gardés en mémoire : un jeton utilisé avant un
  redémarrage de la passerelle peut servir de nouveau après, jusqu'à son `exp`. Avec
  plusieurs passerelles, utilisez un stockage partagé où `jti` est unique (voir le
  contrôle du receveur).
- Si votre outil répond par une erreur, ou si l'appel échoue en chemin, la passerelle
  transmet l'erreur et ne laisse pas de reçu ; le jeton est tout de même utilisé. Si le
  registre ne prend pas un reçu `executed`, l'appel a eu lieu : le journal porte
  `"receipt": "failed"`.
- Le crochet ne bloque que par son code de sortie 2. Claude Code exécute l'appel quand
  le crochet ne peut pas démarrer (commande fausse, Python absent) ou dépasse son
  `timeout` : essayez la commande une fois à la main, et gardez le `timeout`.
- Le crochet vérifie le mandat du côté de l'agent ; il ne remplace pas le contrôle du
  receveur. Il ne tient que tant que l'agent ne peut pas modifier les réglages du
  crochet ni sa politique : ne donnez `file.write` sur ces fichiers à aucun agent.
- Le crochet lie le jeton au SHA-256 de l'entrée de l'outil, pas à son sens : le type
  d'action vient du seul nom de l'outil (`Bash` vaut `shell.run`, quelle que soit la
  commande).
- Les deux journaux sont des fichiers que vous gardez ; ils ne sont ni chaînés ni
  signés. Les reçus que laisse la passerelle sont dans la chaîne du registre
  (`get_proof`, `action_trail`).
