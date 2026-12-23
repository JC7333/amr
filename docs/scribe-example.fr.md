# Exemple : un scribe hospitalier sous mandat

[English version](scribe-example.md)

[`examples/scribe_consultation.py`](../examples/scribe_consultation.py) rejoue, sur votre
machine, ce qui se passe quand un hôpital laisse un scribe IA aider en consultation.
L'hôpital, sa commission, le médecin, le scribe et le dossier patient sont inventés.

```bash
git clone https://github.com/JC7333/amr.git && cd amr && uv sync
uv run python examples/scribe_consultation.py   # affiche chaque réponse, finit par « OK »
```

Trois serveurs AMR partagent un registre jetable. Chacun ne voit que les outils de son rôle :

- le **mandant**, la personne désignée par la commission, qui signe et qui retire ;
- le **scribe**, l'agent ;
- le **dossier patient**, qui reçoit la note et la classe.

## Ce que l'essai montre

1. **Le scribe ne peut pas s'autoriser lui-même.** Il demande son propre mandat et
   reçoit un refus (`root_mandate_needs_principal`) : un agent n'agit que sous un mandat
   qu'une personne lui a donné.
2. **Le mandant signe le mandat.** Il enregistre sa clé une fois, puis signe un mandat
   qui garde la décision de la commission (organe, intitulé, date, référence, personne
   désignée) et, une ligne chacune, les pièces sur lesquelles repose l'autorisation :
   l'inscription au registre des traitements et l'analyse d'impact (délégué à la
   protection des données), l'avis de sécurité (responsable de la sécurité) et la charte
   d'usage ; la validation de la commission est la décision elle-même. Le scribe peut transcrire, rédiger la note, rédiger le courrier et classer
   la note. Il ne peut jamais prescrire, poser un diagnostic, coder, exporter ou effacer
   un dossier, envoyer un courrier, écrire à un patient ni créer un autre agent. Classer
   une note est dans une classe de risque : son autorisation dure 30 secondes et le
   dossier patient doit la revérifier auprès du registre.
3. **Avant chaque acte, le scribe demande une autorisation.** Accordée pour transcrire
   et rédiger. Refusée pour une ordonnance, une proposition de codage et un export
   (interdits), et pour lire le dossier (absent du mandat).
4. **Classer la note validée par un médecin.** Le scribe demande une autorisation dont
   le détail porte qui a validé la note et l'empreinte SHA-256 du texte validé. Le
   dossier patient ne reprend pas ce détail au scribe : il le refait avec ce qu'il sait
   lui-même, le médecin connecté à sa session et le texte qu'il a reçu, puis interroge le
   registre : accepté. Si le texte reçu a un mot changé, l'empreinte ne correspond plus :
   refusé (`action_mismatch`). Dans le script, le médecin connecté et le texte reçu sont
   écrits à la main ; en vrai, ils viennent du dossier patient lui-même. Le scribe déclare ensuite le classement
   dans le journal, avec l'autorisation utilisée, et le dossier patient laisse son propre
   reçu (`record_action_receipt`) : il a classé la note, avec l'empreinte SHA-256 du texte
   qu'il a reçu.
5. **Le mandant retire le mandat**, avec sa signature. Le scribe n'obtient plus aucune
   autorisation, et le dossier patient refuse une autorisation délivrée avant le retrait
   (`mandate_status_revoked`). Il inscrit ce refus, et sa raison, dans un reçu.
6. **La preuve.** `get_proof` rend le mandat, la décision de la commission, la
   déclaration du scribe et le retrait, et vérifie la chaîne des inscriptions, la
   signature du mandat et celle du retrait par le mandant. Pour chaque action, elle
   montre trois lignes distinctes : l'autorisation donnée par le registre, la déclaration
   du scribe et le reçu du dossier patient, et dit laquelle manque. Pour la note classée,
   aucune ne manque ; pour la transcription refusée après le retrait, la déclaration du
   scribe manque.

La suite de tests exécute l'exemple (`tests/test_scribe_example.py`).

## Quand le mandat d'un scribe n'arrête encore rien

Certains scribes sont séparés du dossier patient : ils écrivent un texte, le médecin le
relit et le met lui-même dans le dossier. Rien d'autre ne reçoit ce que le scribe produit,
donc aucun système n'est là pour demander une autorisation, ni pour refuser sans elle. Un
mandat pour un tel outil peut quand même garder par écrit, tel que le mandant le déclare,
qui a décidé ce que l'outil peut faire. Il n'arrête rien : le registre répond quand on
l'interroge, et rien n'oblige l'outil à l'interroger.

Il peut commencer à arrêter quelque chose quand l'outil atteint lui-même un autre système,
par exemple quand :

- il va chercher une donnée dans le dossier patient. Lire compte aussi : dans l'essai,
  le registre refuse `patient_record.read`, parce que le mandat de cet exemple ne le
  prévoit pas ;
- il classe lui-même sa note (`note.file` dans l'essai) ;
- il envoie un courrier ou écrit à un patient (interdit dans l'essai).

À partir de là, le système qui reçoit l'acte peut exiger l'autorisation avant de le
laisser passer, comme le fait le dossier patient à l'étape 4. Un système qui accepte tout
n'est protégé par aucun registre
([`docs/receiver-gate.fr.md`](receiver-gate.fr.md) montre comment l'exiger).

Une question sépare les deux cas : l'outil agit-il dans un autre système, ou une personne
y porte-t-elle le texte de l'outil ? C'est une règle de pratique, pas une règle de droit.
Elle ne dit rien des autres obligations qui s'appliquent à l'outil, avec ou sans mandat.

## Ce que l'essai ne montre pas

- Ce n'est ni un vrai scribe ni un vrai dossier patient : aucune consultation n'est
  transcrite, aucun dossier n'est touché, aucune donnée médicale n'est utilisée.
- Le registre note le validateur que le scribe déclare. Il n'authentifie pas ce médecin.
  C'est le dossier patient qui compare le validateur et le texte à ce qu'il sait (qui est
  connecté, quel texte il reçoit).
- Le registre garde la décision de la commission et les pièces de l'autorisation telles
  que le mandant les déclare. Il ne vérifie pas qu'elles existent, qui les a rendues ni
  ce qu'elles disent.
- Le journal garde ce que le scribe déclare avoir fait. C'est une déclaration, pas la
  preuve que l'acte a eu lieu.
- Le reçu garde ce que le dossier patient déclare avoir fait. Il n'est pas signé, il
  ne prouve pas le contenu : c'est une seconde voix à côté de celle du scribe, rien de plus.
- AMR ne rend un hôpital conforme à aucun texte, et rien ici n'est un conseil juridique.
