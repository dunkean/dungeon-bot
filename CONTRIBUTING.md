# Contribuer

*Issues and pull requests in English are welcome too.*

## Signaler un problème

Ouvrez une [issue](https://github.com/dunkean/dungeon-bot/issues) avec ce que vous avez fait, ce que vous attendiez et ce qui s'est passé. Précisez le navigateur ou le téléphone, et le GPU si la transcription est en cause.

**Ne joignez jamais** d'enregistrement, de transcription réelle, d'empreinte vocale, de lien de table ou de fichier `.env`.

## Proposer une modification

1. Installez le projet avec `make setup`.
2. Gardez une modification ciblée, avec un test pour le comportement changé.
3. Lancez les contrôles :

```bash
make test
make check
cd apps/web && npm run lint
```

4. Dans la pull request, dites ce que vous avez vérifié et ce que vous n'avez pas pu vérifier.

L'interface est en français ; le code et les commentaires sont en anglais. Les conventions du dépôt sont dans [AGENTS.md](AGENTS.md).

Votre contribution est publiée sous la licence du projet, l'[AGPL-3.0](LICENSE).
