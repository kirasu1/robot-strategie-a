# Robot « Kira 2 » — compte DÉMO OANDA

Cassure 4h style Turtle, **achats seulement**, sur 5 marchés : SPX 500, Nasdaq 100, or, argent, Nikkei 225 (JP225).

- **Filtres :** la dernière bougie 4h fermée doit clôturer au-dessus de l'EMA 200, et l'ATR(20) doit valoir au moins
  0,8 × l'ATR(100) (pas de cassure quand le marché est anormalement calme).
- **Entrée :** ordre stop au plus haut des 40 dernières bougies 4h (remplacé à chaque nouvelle bougie).
- **Stop initial :** 1,5 ATR(20) sous l'entrée, placé chez OANDA.
- **Ajout :** une 2e position de même taille à +0,5 ATR, puis stop des deux à 1,5 ATR sous ce 2e prix.
- **Break-even :** stop au prix d'entrée quand le prix a avancé de 1 R.
- **Sortie :** stop remonté au plus bas des 30 dernières bougies (il ne redescend jamais).
- **Taille :** risque de 1,44 % du capital × (ATR100 ÷ ATR20)^1,5. Passe à 1,25 % au-dessus de 100 000.
- **Marge :** si la marge disponible ne suffit pas, le robot réduit la taille de l'entrée (comme le backtest) et te prévient.
- **Maximum 3 marchés en position en même temps.** Une cassure qui arrive quand 3 marchés sont déjà pris est ignorée, comme dans le backtest.
- **Arrêt de sécurité :** plus aucune nouvelle entrée si le compte baisse de 50 %.

Il tourne sur GitHub toutes les heures (à hh:03). Ton ordinateur peut rester éteint.

**Sécurité :** l'adresse du serveur DÉMO d'OANDA est écrite dans le code. Une clé de vrai compte ne
fonctionne pas sur ce serveur : le robot ne peut pas toucher à de l'argent réel.

## Installation (dans ton dépôt GitHub du robot actuel)
1. **Envoie les fichiers :** « Add file » → « Upload files » : `bot_a.py`, `strategy_a.py`, `state_a.json`, `LISEZMOI_A.md`
   et `requirements.txt` (il remplace l'ancien : il ajoute pandas et numpy).
2. **Crée le workflow :** « Add file » → « Create new file ». Tape exactement `.github/workflows/bot_a.yml` comme nom
   et colle le contenu du fichier `bot_a.yml`.
3. **Secrets :** les mêmes que l'ancien robot (`OANDA_TOKEN`, `OANDA_ACCOUNT`, `NTFY_TOPIC`). Rien à refaire.
4. **Arrête l'ancien robot OB :** onglet **Actions** → « Robot OB Heikin Ashi (démo OANDA) » → « ··· » → **Disable workflow**.
5. **Premier lancement :** onglet **Actions** → « Robot Kira 2 (démo OANDA) » → **Run workflow**.

## Notifications (ntfy)
Tu reçois un message à chaque :
- nouveau trade, ajout ou trade fermé (avec le résultat) ;
- cassure ignorée (maximum de 3 positions atteint) ;
- marché indisponible sur ton compte ;
- position trop petite pour ton capital ;
- erreur ou arrêt de sécurité.

## Réglages
Dans `.github/workflows/bot_a.yml` :
- `RISK_PCT` : risque par trade en % sous le seuil ;
- `RISK_PCT_ABOVE` : risque par trade en % au-dessus du seuil ;
- `RISK_THRESHOLD` : le seuil ;
- `MAX_DRAWDOWN_PCT` : l'arrêt de sécurité.

## Arrêter le robot
Onglet **Actions** → le workflow → « ··· » → **Disable workflow**. Les trades ouverts gardent leur stop chez OANDA.
Pense aussi à annuler les ordres en attente dans OANDA.

## À savoir
- **Petit compte :** avec quelques milliers de dollars, certaines positions (or, Nikkei) peuvent être plus petites que le
  minimum d'OANDA. Le robot les ignore et te prévient une fois par jour.
- **Ne trade pas ces 5 marchés à la main sur ce compte :** le robot ne gère que ses propres trades (étiquette `strat-a-bot`).
- **Retards de GitHub :** GitHub peut lancer le robot avec quelques minutes de retard. Les stops, eux, sont toujours chez OANDA.
- **Marché fermé :** quand un marché est fermé (fin de semaine), le robot le saute et place ses ordres à la réouverture.
- **Vérification :** en simulation heure par heure de 2024 à 2026, le robot a reproduit 97 % des trades du backtest,
  avec le même total en R (365,0 contre 365,3, sans frais).
