@echo off
chcp 65001 >nul
setlocal
set SERVER=2.26.81.136
set SSHOPT=-o StrictHostKeyChecking=accept-new -o ConnectTimeout=20 -o ServerAliveInterval=15 -o ServerAliveCountMax=40 -o PreferredAuthentications=password,keyboard-interactive -o PubkeyAuthentication=no
cd /d "%~dp0"

:menu
cls
echo ==========================================
echo    WipoGram - сервер %SERVER%  (gramsrv)
echo ==========================================
echo   1 - Установить / обновить сервер
echo   2 - Проверить состояние сервера
echo   3 - Скачать ключ сервера (server_rsa.pub)
echo   4 - Админка (подарки, звёзды) + код входа
echo   5 - Подарки: скачать каталог официальных подарков
echo   6 - Название WipoGram вместо Telesrv (везде)
echo   7 - Кошелёк GRAM: баланс в профиле как в Telegram
echo   8 - Выдать / списать GRAM пользователю
echo   9 - Выдать рейтинг (уровень профиля)
echo  10 - GRAM-бот: переводы GRAM между людьми
echo  11 - Бот в Telegram: вход по номеру +7 и админ-панель /admin
echo  12 - Mini App (WipoGram Shard): загрузить приложение в бота
echo  13 - Реакции, эмодзи и эффекты из Telegram
echo   0 - Выход
echo.
set "CH="
set /p CH=Выбери цифру и нажми Enter: 
if "%CH%"=="1" goto install
if "%CH%"=="2" goto check
if "%CH%"=="3" goto getkey
if "%CH%"=="4" goto admin
if "%CH%"=="5" goto gifts
if "%CH%"=="6" goto brand
if "%CH%"=="7" goto wallet
if "%CH%"=="8" goto gram
if "%CH%"=="9" goto rating
if "%CH%"=="10" goto grambot
if "%CH%"=="11" goto adminbot
if "%CH%"=="12" goto miniapp
if "%CH%"=="13" goto reactions
exit /b

rem ---------- проверка, что SSH отвечает ----------
:ping
echo.
echo Проверяю сервер (до 30 секунд)...
powershell -NoProfile -Command ^
 "$c=New-Object Net.Sockets.TcpClient; try { $t=$c.BeginConnect('%SERVER%',22,$null,$null); if(-not $t.AsyncWaitHandle.WaitOne(10000)){exit 2}; $c.EndConnect($t); $s=$c.GetStream(); $s.ReadTimeout=20000; $b=New-Object byte[] 64; $n=$s.Read($b,0,64); if([Text.Encoding]::ASCII.GetString($b,0,$n) -like 'SSH-*'){exit 0}else{exit 3} } catch { exit 3 } finally { $c.Close() }"
set R=%errorlevel%
if "%R%"=="0" goto ping_ok
echo.
if "%R%"=="2" (
  echo [X] Сервер не отвечает. Перезагрузи его в панели play2go и попробуй через 2 минуты.
) else (
  echo [!] Сервер живой, но очень занят. Подожди 10 минут и выбери пункт 2.
)
echo.
pause
exit /b 1

:ping_ok
echo [OK] Сервер отвечает.
rem после переустановки ОС у сервера новый ключ - убираем старый
ssh-keygen -R %SERVER% >nul 2>&1
echo.
echo Сейчас появится строка  root@%SERVER%'s password:
echo Введи пароль root (символы НЕ видны - это нормально) и нажми Enter.
echo.
exit /b 0

rem ---------- установка ----------
:install
if not exist "install_server.sh" (
  echo [X] Рядом нет файла install_server.sh - положи его в эту же папку.
  pause
  goto menu
)
call :ping
if errorlevel 1 goto menu
ssh %SSHOPT% root@%SERVER% "tr -d '\r' > /root/install_server.new; P=$(cat /root/install.pid 2>/dev/null); if [ -n \"$P\" ] && kill -0 $P 2>/dev/null; then echo '=== Установка УЖЕ идёт, показываю её ход ==='; else mv /root/install_server.new /root/install_server.sh; : > /root/install.log; ( nohup bash /root/install_server.sh > /root/install.log 2>&1 & echo $! > /root/install.pid ); P=$(cat /root/install.pid); fi; tail -n 40 -f --pid=$P /root/install.log" < install_server.sh
echo.
echo Если связь оборвалась - установка продолжается. Проверка: пункт 2.
echo Когда установка закончится - выбери пункт 3, чтобы скачать ключ сервера.
pause
goto menu

rem ---------- проверка ----------
:check
call :ping
if errorlevel 1 goto menu
echo Проверяю порты снаружи...
powershell -NoProfile -Command "foreach($p in 2398,2401,15432,16379,2600){ $c=New-Object Net.Sockets.TcpClient; $ok=$c.BeginConnect('%SERVER%',$p,$null,$null).AsyncWaitHandle.WaitOne(3000) -and $c.Connected; $c.Close(); $want = if($p -in 2398,2401){'должен быть ОТКРЫТ'}else{'должен быть ЗАКРЫТ'}; Write-Host ('  порт {0}: {1}  - {2}' -f $p, $(if($ok){'открыт'}else{'закрыт'}), $want) }"
echo.
ssh %SSHOPT% root@%SERVER% "echo '=== Память ==='; free -h; echo; P=$(cat /root/install.pid 2>/dev/null); if [ -n \"$P\" ] && kill -0 $P 2>/dev/null; then echo '>>> Установка ИДЁТ'; else echo '>>> Установка не идёт (закончилась или не начиналась)'; fi; echo; echo '=== Последние строки установки ==='; tail -n 20 /root/install.log 2>/dev/null || echo 'лога нет'; echo; echo '=== Контейнеры ==='; docker ps --format 'table {{.Names}}\t{{.Status}}' 2>/dev/null"
echo.
pause
goto menu

rem ---------- ключ сервера ----------
:getkey
call :ping
if errorlevel 1 goto menu
ssh %SSHOPT% root@%SERVER% "cat /root/server_rsa.pub" > server_rsa.pub
findstr /c:"BEGIN RSA PUBLIC KEY" server_rsa.pub >nul
if errorlevel 1 (
  echo [X] Ключа пока нет - установка ещё не закончилась или упала. Проверь пункт 2.
  del server_rsa.pub >nul 2>&1
) else (
  echo [OK] Ключ сохранён в файл server_rsa.pub рядом с этим bat.
  echo      Загрузи его на GitHub в папку branding.
  type server_rsa.pub
)
echo.
pause
goto menu

rem ---------- админка через SSH-туннель ----------
:admin
call :ping
if errorlevel 1 goto menu
ssh %SSHOPT% root@%SERVER% "awk -F= '$1==\"TELESRV_ADMIN_UI_PASSWORD\"{print \"Admin password: \" $2} $1==\"TELESRV_DEV_AUTH_CODE\"{print \"Login code: \" $2}' /opt/gramsrv/deploy/docker/.env"
echo.
echo Сейчас ещё раз введи пароль root - откроется туннель к админке.
echo Админка будет на http://127.0.0.1:2600 - браузер откроется сам.
echo ПОКА ЭТО ОКНО ОТКРЫТО - админка работает. Закрыл окно - туннель закрыт.
echo.
start "" cmd /c "timeout /t 12 >nul & start http://127.0.0.1:2600"
ssh %SSHOPT% -N -L 2600:127.0.0.1:2600 root@%SERVER%
pause
goto menu

rem ---------- каталог официальных подарков ----------
:gifts
if not exist "gifts.sh" (
  echo [X] Рядом нет файла gifts.sh - положи его в эту же папку.
  pause
  goto menu
)
call :ping
if errorlevel 1 goto menu
echo Загружаю скрипт на сервер...
ssh %SSHOPT% root@%SERVER% "tr -d '\r' > /root/gifts.sh" < gifts.sh
echo.
echo Ещё раз введи пароль root - начнётся сборка утилиты и вход в Telegram по QR.
echo Окно станет белым, чтобы QR-код читался телефоном.
echo.
rem при обрыве связи переподключаемся: сборка и скачивание на сервере продолжаются сами
timeout /t 8 /nobreak >nul
set TRY=0
:gifts_run
color F0
ssh %SSHOPT% -t root@%SERVER% "bash /root/gifts.sh"
set RC=%errorlevel%
color 07
if not "%RC%"=="255" goto gifts_done
set /a TRY+=1
if %TRY% GEQ 10 goto gifts_done
echo.
echo Связь оборвалась - на сервере всё продолжается. Переподключаюсь через 15 секунд (%TRY% из 10)...
timeout /t 15 /nobreak >nul
goto gifts_run
:gifts_done
echo.
echo Если в конце было ГОТОВО - подарки уже в маркете. Если связь так и не вернулась - просто снова пункт 5.
pause
goto menu

rem ---------- название мессенджера ----------
:brand
if not exist "brand.sh" (
  echo [X] Рядом нет файла brand.sh - положи его в эту же папку.
  pause
  goto menu
)
call :ping
if errorlevel 1 goto menu
echo Загружаю скрипт на сервер...
ssh %SSHOPT% root@%SERVER% "tr -d '\r' > /root/brand.sh" < brand.sh
timeout /t 8 /nobreak >nul
echo.
echo Ещё раз введи пароль root - название поменяется на WipoGram и сервер перезапустится.
set TRY=0
:brand_run
ssh %SSHOPT% -t root@%SERVER% "bash /root/brand.sh"
if not "%errorlevel%"=="255" goto brand_done
set /a TRY+=1
if %TRY% GEQ 3 goto brand_done
echo Соединение сброшено - повтор через 15 секунд...
timeout /t 15 /nobreak >nul
goto brand_run
:brand_done
pause
goto menu

rem ---------- кошелёк GRAM ----------
:wallet
if not exist "wallet.sh" (
  echo [X] Рядом нет файла wallet.sh - положи его в эту же папку.
  pause
  goto menu
)
call :ping
if errorlevel 1 goto menu
echo Загружаю скрипт на сервер...
ssh %SSHOPT% root@%SERVER% "tr -d '\r' > /root/wallet.sh" < wallet.sh
timeout /t 8 /nobreak >nul
echo.
echo Ещё раз введи пароль root. Потом стартовый баланс в GRAM (Enter = 10).
echo Сервер пересоберётся (10-40 минут) - окно не закрывай.
set TRY=0
:wallet_run
ssh %SSHOPT% -t root@%SERVER% "bash /root/wallet.sh"
if not "%errorlevel%"=="255" goto wallet_done
set /a TRY+=1
if %TRY% GEQ 3 goto wallet_done
echo Соединение сброшено - повтор через 15 секунд...
timeout /t 15 /nobreak >nul
goto wallet_run
:wallet_done
pause
goto menu

rem ---------- выдача GRAM ----------
:gram
if not exist "gram.sh" (
  echo [X] Рядом нет файла gram.sh - положи его в эту же папку.
  pause
  goto menu
)
call :ping
if errorlevel 1 goto menu
echo Загружаю скрипт на сервер...
ssh %SSHOPT% root@%SERVER% "tr -d '\r' > /root/gram.sh" < gram.sh
timeout /t 8 /nobreak >nul
echo.
echo Ещё раз введи пароль root. Потом: кому (@юзернейм, телефон или ID) и сколько GRAM.
echo Перезапуск сервера не нужен, выдача сразу.
set TRY=0
:gram_run
ssh %SSHOPT% -t root@%SERVER% "bash /root/gram.sh"
if not "%errorlevel%"=="255" goto gram_done
set /a TRY+=1
if %TRY% GEQ 3 goto gram_done
echo Соединение сброшено - повтор через 15 секунд...
timeout /t 15 /nobreak >nul
goto gram_run
:gram_done
pause
goto menu

rem ---------- GRAM-бот ----------
:grambot
if not exist "grambot.py" (
  echo [X] Рядом нет файла grambot.py - положи его в эту же папку.
  pause
  goto menu
)
if not exist "grambot.sh" (
  echo [X] Рядом нет файла grambot.sh - положи его в эту же папку.
  pause
  goto menu
)
call :ping
if errorlevel 1 goto menu
echo Загружаю скрипт на сервер...
ssh %SSHOPT% root@%SERVER% "tr -d '\r' > /root/grambot.py" < grambot.py
timeout /t 5 /nobreak >nul
ssh %SSHOPT% root@%SERVER% "tr -d '\r' > /root/grambot.sh" < grambot.sh
timeout /t 8 /nobreak >nul
echo.
echo Введи пароль root ещё раз. Потом токен бота из @BotFather (в WipoGram).
echo Пересборка не нужна, сервер перезапустится один раз ~20 секунд.
set TRY=0
:grambot_run
ssh %SSHOPT% -t root@%SERVER% "bash /root/grambot.sh"
if not "%errorlevel%"=="255" goto grambot_done
set /a TRY+=1
if %TRY% GEQ 3 goto grambot_done
echo Соединение сброшено - повтор через 15 секунд...
timeout /t 15 /nobreak >nul
goto grambot_run
:grambot_done
pause
goto menu

rem ---------- админ-бот ----------
:adminbot
if not exist "adminbot.py" (
  echo [X] Рядом нет файла adminbot.py - положи его в эту же папку.
  pause
  goto menu
)
if not exist "adminbot.sh" (
  echo [X] Рядом нет файла adminbot.sh - положи его в эту же папку.
  pause
  goto menu
)
call :ping
if errorlevel 1 goto menu
echo Загружаю скрипт на сервер...
ssh %SSHOPT% root@%SERVER% "tr -d '\r' > /root/adminbot.py" < adminbot.py
timeout /t 5 /nobreak >nul
ssh %SSHOPT% root@%SERVER% "tr -d '\r' > /root/adminbot.sh" < adminbot.sh
timeout /t 8 /nobreak >nul
echo.
echo Введи пароль root ещё раз. Потом токен бота из @BotFather в НАСТОЯЩЕМ Telegram.
echo В конце будет код /claim - отправь его своему боту в Telegram.
set TRY=0
:adminbot_run
ssh %SSHOPT% -t root@%SERVER% "bash /root/adminbot.sh"
if not "%errorlevel%"=="255" goto adminbot_done
set /a TRY+=1
if %TRY% GEQ 3 goto adminbot_done
echo Соединение сброшено - повтор через 15 секунд...
timeout /t 15 /nobreak >nul
goto adminbot_run
:adminbot_done
pause
goto menu

rem ---------- реакции ----------
:reactions
if not exist "reactions.sh" (
  echo [X] Рядом нет файла reactions.sh - положи его в эту же папку.
  pause
  goto menu
)
call :ping
if errorlevel 1 goto menu
echo Загружаю скрипт (пароль root спросят 2 раза)...
ssh %SSHOPT% root@%SERVER% "tr -d '\r' > /root/reactions.sh" < reactions.sh
timeout /t 3 /nobreak >nul
ssh %SSHOPT% -t root@%SERVER% "bash /root/reactions.sh"
pause
goto menu

rem ---------- Mini App ----------
:miniapp
if not exist "miniapp.html" (
  echo [X] Рядом нет файла miniapp.html - положи его в эту же папку.
  pause
  goto menu
)
if not exist "miniapp.sh" (
  echo [X] Рядом нет файла miniapp.sh - положи его в эту же папку.
  pause
  goto menu
)
call :ping
if errorlevel 1 goto menu
echo Загружаю приложение на сервер (пароль root спросят 3 раза)...
ssh %SSHOPT% root@%SERVER% "mkdir -p /root/wipo-miniapp && cat > /root/wipo-miniapp/index.html.new && mv /root/wipo-miniapp/index.html.new /root/wipo-miniapp/index.html" < miniapp.html
timeout /t 3 /nobreak >nul
ssh %SSHOPT% root@%SERVER% "tr -d '\r' > /root/miniapp.sh" < miniapp.sh
timeout /t 3 /nobreak >nul
ssh %SSHOPT% -t root@%SERVER% "bash /root/miniapp.sh"
pause
goto menu

rem ---------- рейтинг ----------
:rating
if not exist "rating.sh" (
  echo [X] Рядом нет файла rating.sh - положи его в эту же папку.
  pause
  goto menu
)
call :ping
if errorlevel 1 goto menu
echo Загружаю скрипт на сервер...
ssh %SSHOPT% root@%SERVER% "tr -d '\r' > /root/rating.sh" < rating.sh
timeout /t 8 /nobreak >nul
echo.
echo Ещё раз введи пароль root. Потом: кому (@юзернейм, телефон или ID) и какой уровень.
echo Перезапуск сервера не нужен, выдача сразу.
set TRY=0
:rating_run
ssh %SSHOPT% -t root@%SERVER% "bash /root/rating.sh"
if not "%errorlevel%"=="255" goto rating_done
set /a TRY+=1
if %TRY% GEQ 3 goto rating_done
echo Соединение сброшено - повтор через 15 секунд...
timeout /t 15 /nobreak >nul
goto rating_run
:rating_done
pause
goto menu
