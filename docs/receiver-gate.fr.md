# Le receveur exige le jeton avant que l'outil s'exécute

[English version](receiver-gate.md)

Le registre signe ou refuse. Il ne se tient pas entre l'agent et votre système : un
agent qui appelle votre outil sans passer par le registre n'est pas arrêté par le
registre. Ce qui l'arrête, c'est le receveur, quand il exige, avant d'agir, un jeton
signé par le registre pour cet appel précis.

[`examples/receiver_gate.py`](../examples/receiver_gate.py) fait ce contrôle, en peu de
lignes, prêt à copier : `ReceiverGate` enveloppe un outil, `RegistryClient` porte les
deux appels faits au registre. Pour le lancer sur votre machine :

```bash
git clone https://github.com/JC7333/amr.git && cd amr && uv sync
uv run python examples/receiver_gate.py
```

Il rejoue sept appels à un outil de paiement sur un registre jetable et vérifie chacun.
La clinique, l'agent et les factures sont inventés ; rien ne sort de la machine.

## Ce que fait le contrôle, dans l'ordre

1. **Pas de jeton, pas d'appel** (`token_missing`). Les arguments de l'outil sont des
   chaînes de caractères (`arguments_not_strings`).
2. **Hors ligne**, avec la clé publique du registre : signature Ed25519, algorithme fixé
   à EdDSA (jamais lu dans le jeton), `iss`, `aud` (vous), `exp`, `nbf`. Refus :
   `bad_signature`, `malformed`, `wrong_audience`, `wrong_issuer`, `token_expired`,
   `token_not_yet_valid`.
3. **Un jeton, un usage.** Un jeton que ce contrôle a déjà vu, accepté ou refusé, est
   refusé (`token_already_used`).
4. **Hors ligne** : le type d'action scellé dans le jeton (`amr_action_type`) est celui
   que l'outil fait (`action_type_mismatch`), et `amr_action_hash` est égal à l'empreinte
   que le contrôle recalcule à partir des arguments mêmes avec lesquels l'outil va
   s'exécuter (`action_mismatch`).
5. **Avant un geste irréversible**, ou quand le jeton le demande (`amr_registry_check`),
   le contrôle interroge à nouveau le registre avec `check_action_token` : un mandat
   retiré ou suspendu après l'émission du jeton est refusé ici
   (`mandate_status_revoked`, `mandate_status_suspended`, et les autres motifs de
   `check_action_token`).
6. L'outil s'exécute, puis le contrôle laisse son reçu avec `record_action_receipt` :
   `executed`, ou `refused` avec le motif (à partir de l'étape 4, et pour un jeton
   expiré).

## Ce qu'il faut adapter

- `RegistryClient`. L'exemple appelle les outils d'AMR dans le même processus. En
  production, appelez `check_action_token` et `record_action_receipt` par votre propre
  canal MCP vers le registre, lancé avec le profil receveur
  (`AMR_TOOL_PROFILE=receiver`), jamais par l'agent : un résultat de contrôle relayé
  par l'agent ne prouve rien.
- La mémoire des jetons déjà vus. L'exemple la garde en mémoire vive. Avec plusieurs
  processus, ou après un redémarrage, il faut une table partagée où `jti` est unique.
- Ce que le contrôle met dans l'empreinte. Vous fixez `action_type` pour chaque outil.
  `arguments` sont les arguments exacts de l'outil : l'agent doit demander son jeton
  avec ces mêmes arguments comme `metadata`. `action` est le texte que l'agent a envoyé
  avec son appel ; l'empreinte le lie, mais il n'a pas de sens pour vous. Tout argument
  qui compte (un montant, un destinataire) doit être un argument de l'outil, pour être
  dans l'empreinte.

## Limites

- Le contrôle protège les outils qu'il enveloppe. Un outil laissé à côté ne l'est pas.
- Entre deux interrogations du registre, un jeton reste valable jusqu'à son `exp` (cinq
  minutes par défaut, `AMR_TOKEN_LIFETIME_SECONDS`, jamais au-delà de la fin du
  mandat). Déclarez un geste irréversible pour que le registre soit interrogé au
  moment d'agir.
- Si l'outil lève une erreur, aucun reçu n'est laissé ; le jeton est tout de même
  consommé. Si le registre refuse le reçu, sa réponse est dans `GateResult.receipt`.
- Aucune tolérance d'horloge par défaut (`leeway_seconds=0`) : réglez-la si votre
  horloge et celle du registre dérivent.
- Un reçu est ce que le receveur déclare ; il n'est pas signé (voir
  `docs/action-receipt-spec.md`).
- `examples/scribe_consultation.py` montre les mêmes contrôles par MCP, avec trois
  serveurs.
- Sans écrire de code : [`docs/mcp-gateway.fr.md`](mcp-gateway.fr.md) pose ce contrôle
  devant un serveur MCP sous forme de passerelle, et donne un crochet avant l'appel
  d'outil pour les agents de codage.
