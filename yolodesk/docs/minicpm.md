# MiniCPM5 (model lokalny) w Yolodesk

Preset `minicpm` uruchamia Pi z modelem [MiniCPM5-15B-A2.5B](https://huggingface.co/openbmb/MiniCPM5-15B-A2.5B-GGUF) (Q4_K_M) na procesorze VM. Jest do trudniejszych zadań niż [Maple](maple.md), przy których można poczekać. Widoczność presetu, zatwierdzanie przez AAP, sesje i aktualizacja działają tak samo jak u Maple.

## Różnice względem Maple

| | Maple | MiniCPM5 |
|---|---|---|
| Pobierany plik | 5,9 GB | 9,1 GB |
| RAM serwera | ok. 6 GB | ok. 10 GB |
| Minimum RAM VM | 8 GB | 16 GB |
| Czytanie promptu | 128 tok./s | 38 tok./s |
| Generowanie | 46 tok./s | 15 tok./s |
| Port | 8036 | 8037 |

Prędkości zmierzył `llama-bench` na VM z 4 rdzeniami i7-8700 (prompt 2048 tokenów).

## Pamięć

Serwer działa z `-lm none`. Z domyślnym mmap model byłby w pamięci dwa razy: jako plik i po przepakowaniu, razem ok. 15 GB.

Na VM z 16 GB Maple i MiniCPM5 nie mieszczą się w pamięci jednocześnie. Dlatego:

- Usługa `yolodesk-minicpm` przed startem czeka na 10,5 GB wolnej pamięci, a gdy Maple się ładuje lub nie śpi, na 17 GB. Gdy wybrane są oba modele, preset `minicpm` może się więc pojawić dopiero, gdy Maple zaśnie (po 10 minutach bezczynności).
- Start sesji kończy się błędem, gdy serwer śpi, a wolnych jest mniej niż 10,5 GB.
- Prompt w już otwartej sesji budzi serwer bez sprawdzania pamięci. Nie używaj więc na takiej VM sesji obu modeli naraz: gdy pamięci zabraknie, system w pierwszej kolejności zatrzyma serwer MiniCPM5, który potem uruchomi się ponownie.
