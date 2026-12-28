# Maple (model lokalny) w Yolodesk

Preset `maple` uruchamia [Pi](https://github.com/earendil-works/pi) (runtime sesji `pi`) z modelem Maple Preview, który działa na procesorze VM przez `llama-server`. Nie ma limitu użycia, ale nadaje się do drobnych zadań: przy długim kontekście wyraźnie zwalnia, a serwer obsługuje naraz jedną sesję.

## Kiedy preset jest widoczny

Agent zgłasza `local_models: ["maple"]`, gdy na hoście jest `pi`, plik `pi_yolodesk_extension.js` i odpowiada `http://127.0.0.1:8036/props`. Bez tego New session nie pokazuje presetu. Uśpiony serwer też się liczy. Start sesji kończy się czytelnym błędem, gdy serwer nie działa albo śpi, a wolnych jest mniej niż 6,5 GB RAM.

## Instalacja na VM

Instaluje go krok `maple` w `[[boot.steps]]`, tylko gdy przy pierwszej konfiguracji zaznaczono Maple. Opcja jest wyszarzona, gdy VM ma dostać mniej niż 8 GB RAM; zalecane jest 12 GB.

Krok instaluje llama.cpp w przypiętej wersji, a Pi osobny krok `pi`. Model (5,5 GB, przypięta rewizja) pobiera sam `llama-server` przy pierwszym uruchomieniu, w tle, więc start VM na niego nie czeka. Preset pojawia się, gdy model jest gotowy. Przerwane pobieranie jest wznawiane. Postęp widać w VM po rozmiarze plików w `/persist/yolodesk/maple`. To dysk danych, więc reset systemu nie usuwa modelu.

Na istniejącej VM checkboxa już nie ma. Trzeba skopiować kroki `pi` i `maple` z `DEFAULT_CONFIG_TOML` w [`vm_builder.py`](../vm_builder.py) do `config.toml` (karta VM), **zmienić nazwę tego drugiego**, np. na `maple-local`, ustawić `ram_gb` i zrestartować VM. Krok o nazwie `maple` jest pomijany, jeśli nie wybrano go w checkboxie.

Usługa `yolodesk-maple` trzyma tylko `llama-server`, na localhost. Zajmuje on około 6 GB RAM, a po 10 minutach bezczynności zasypia i oddaje pamięć. Budzi go następny prompt.

## Zatwierdzanie przez AAP

Pi samo nie pyta o zgodę, więc jedyną bramką jest [`pi_yolodesk_extension.js`](../../yolodesk-agent/pi_yolodesk_extension.js). Każde wywołanie narzędzia przekazuje do `copilot_aap_hook.py` i blokuje wszystko poza jawną zgodą. Bez pliku rozszerzenia sesja nie wystartuje. Inne rozszerzenia, serwery MCP i ustawienia Pi z projektu są wyłączone.

Maple często szuka projektu w `/workspace`. W VM to link do `/home/flynn`, tworzony przy każdym starcie.

Auto-review nadal wysyła kod do modeli w chmurze.

## Sesje

Sesja startuje w `~`, jak u innych agentów, a katalogi projektu zna z metadanych w pierwszym prompcie. Wznawiana jest w katalogu, w którym powstała. Pliki leżą w `~/.pi/agent/sessions/`. Pi zapisuje je dopiero po pierwszej odpowiedzi modelu, a ID sesji nie widać w procesie, dlatego rozszerzenie zapisuje je w `~/.local/state/yolodesk-agent/pi-live/<pid>.json`. Sesji Pi uruchomionej poza Yolodesk nie da się rozpoznać jako działającej.

## Aktualizacja

Najpierw serwer Yolodesk, potem yolodesk-agent: starszy serwer odrzuca cały raport, w którym jest sesja `pi`.
