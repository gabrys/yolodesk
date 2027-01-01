# MiniCPM5 (model lokalny) w Yolodesk

Preset `minicpm` uruchamia [Pi](https://github.com/earendil-works/pi) (runtime sesji `pi`) z modelem [MiniCPM5-15B-A2.5B](https://huggingface.co/openbmb/MiniCPM5-15B-A2.5B-GGUF) (Q4_K_M), który działa na procesorze VM przez `llama-server`. Nie ma limitu użycia, ale jest powolny, zwłaszcza przy długim kontekście, a serwer obsługuje naraz jedną sesję.

Na VM z 4 rdzeniami i7-8700 `llama-bench` zmierzył 38 tok./s przy czytaniu promptu (2048 tokenów) i 15 tok./s przy generowaniu.

## Kiedy preset jest widoczny

Agent zgłasza `local_models: ["minicpm"]`, gdy na hoście jest `pi`, plik `pi_yolodesk_extension.js` i odpowiada `http://127.0.0.1:8037/props`. Bez tego New session nie pokazuje presetu. Uśpiony serwer też się liczy. Start sesji kończy się czytelnym błędem, gdy serwer nie działa albo śpi, a wolnych jest mniej niż 10,5 GB RAM.

## Instalacja na VM

Instaluje go krok `minicpm` z `BOOT_STEPS` w [`vm_builder.py`](../vm_builder.py), tylko gdy MiniCPM5 jest zaznaczone przy pierwszej konfiguracji albo później w karcie VM. Zmiana działa od następnego startu VM. Opcja jest wyszarzona, gdy VM ma dostać mniej niż 16 GB RAM.

Krok instaluje llama.cpp w przypiętej wersji, a Pi osobny krok `pi`. Model (9,1 GB, przypięta rewizja) pobiera sam `llama-server` przy pierwszym uruchomieniu, w tle, więc start VM na niego nie czeka. Preset pojawia się, gdy model jest gotowy. Przerwane pobieranie jest wznawiane. Postęp widać w VM po rozmiarze plików w `/persist/yolodesk/minicpm`. To dysk danych, więc reset systemu nie usuwa modelu.

## Pamięć

Usługa `yolodesk-minicpm` trzyma tylko `llama-server`, na localhost. Startuje od razu, bez sprawdzania wolnej pamięci. Zajmuje około 10 GB RAM, a po 10 minutach bezczynności zasypia i oddaje pamięć. Budzi go następny prompt, w otwartej sesji też bez sprawdzania pamięci. Gdy pamięci zabraknie, system w pierwszej kolejności zatrzyma ten serwer, który potem uruchomi się ponownie.

Serwer działa z `-lm none`. Z domyślnym mmap model byłby w pamięci dwa razy: jako plik i po przepakowaniu, razem ok. 15 GB.

## Zatwierdzanie przez AAP

Pi samo nie pyta o zgodę, więc jedyną bramką jest [`pi_yolodesk_extension.js`](../../yolodesk-agent/pi_yolodesk_extension.js). Każde wywołanie narzędzia przekazuje do `copilot_aap_hook.py` i blokuje wszystko poza jawną zgodą. Bez pliku rozszerzenia sesja nie wystartuje. Inne rozszerzenia, serwery MCP i ustawienia Pi z projektu są wyłączone.

Modele często szukają projektu w `/workspace`. W VM to link do `/home/flynn`, tworzony przy każdym starcie.

Auto-review nadal wysyła kod do modeli w chmurze.

## Sesje

Sesja startuje w `~`, jak u innych agentów, a katalogi projektu zna z metadanych w pierwszym prompcie. Wznawiana jest w katalogu, w którym powstała. Sesje usuniętego modelu Maple wznawiają się na MiniCPM5. Pliki leżą w `~/.pi/agent/sessions/`. Pi zapisuje je dopiero po pierwszej odpowiedzi modelu, a ID sesji nie widać w procesie, dlatego rozszerzenie zapisuje je w `~/.local/state/yolodesk-agent/pi-live/<pid>.json`. Sesji Pi uruchomionej poza Yolodesk nie da się rozpoznać jako działającej.

## Aktualizacja

Najpierw serwer Yolodesk, potem yolodesk-agent: starszy serwer odrzuca cały raport, w którym jest sesja `pi`.
