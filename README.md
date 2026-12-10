# tap-alerts

Recebe no telemóvel (Telegram) um aviso sempre que um avião da **TAP Air Portugal**
(callsign `TAP…`) declara emergência ou parece divergir.

- 🚨 **Emergência**: squawk 7700 / 7600 / 7500, ou estado de emergência ADS-B
  (`general`, `minfuel`, `nordo`, `unlawful`, `downed`).
- ⚠️ **Possível divergência**: o avião está a descer (ou aterrou) longe do destino
  previsto para aquele voo.
- ↩️ **Possível regresso à origem**: afastou-se e voltou a descer perto do aeroporto de partida.
- ✅ Aviso quando a emergência deixa de ser indicada.

Só usa Python 3 (biblioteca padrão, sem `pip`). Gasta ~20 MB de RAM e quase nada de CPU.

## Como funciona

A cada 60 s:

1. Pergunta à API ADS-B quais os aviões com squawk 7700, 7600 e 7500 e guarda os de callsign `TAP`
   (apanha também aviões alugados com outra matrícula).
2. Pergunta pela frota com matrículas portuguesas `CS-T??` e `CS-DJ?` (cerca de 700 matrículas, em 3 pedidos)
   e fica com os que voam com callsign `TAP`. Isto dá o estado de emergência ADS-B e a posição de todos os voos TAP.
3. Para cada voo TAP, obtém a rota prevista (origem → destino) no [adsbdb](https://www.adsbdb.com) (cache de 12 h).
   Se o avião estiver abaixo de 6000 ft, a descer ou no solo, a mais de 60 km do destino e da origem,
   em duas leituras seguidas, envia um aviso de divergência com o aeroporto mais próximo.
4. Guarda em `/var/lib/tap-alerts/state.json` os alertas já enviados para não repetir (6 h).

São cerca de 6 pedidos por minuto, com 1,5 s entre pedidos, abaixo do limite de 1 pedido/s das APIs.

### Fontes de dados

| Dados | Fonte | Notas |
|---|---|---|
| Posições ADS-B | [airplanes.live](https://airplanes.live/api-guide) (por omissão), [adsb.lol](https://api.adsb.lol/docs) (reserva) ou [adsb.fi](https://github.com/adsbfi/opendata) | Gratuitas, uso pessoal e não comercial, sem garantias |
| Rotas por callsign | [adsbdb](https://www.adsbdb.com) | Base de dados comunitária, pode estar desatualizada |
| Aeroportos | [OurAirports](https://ourairports.com/data/) | Domínio público, descarregado uma vez por mês |

### Limitações

- **Divergências dão falsos positivos.** A rota vem de uma base de dados comunitária e às vezes
  está errada ou é de outro dia; voos de posicionamento, treino ou com o mesmo número em várias
  pernas também podem disparar o aviso. Use-o como "vale a pena ir ver", não como certeza.
- As emergências só aparecem se o avião estiver ao alcance de recetores ADS-B (no meio do Atlântico
  pode não haver cobertura).
- As APIs gratuitas podem mudar ou cair sem aviso; por isso há uma fonte de reserva.

## 1. Criar o bot do Telegram

1. No Telegram, abra uma conversa com **@BotFather** e envie `/newbot`.
2. Escolha um nome (ex.: `Alertas TAP`) e um username que acabe em `bot` (ex.: `alertas_tap_bruno_bot`).
3. O BotFather responde com o **token** (algo como `123456789:AAH...`). Guarde-o.
4. Abra uma conversa com o seu bot novo e envie-lhe qualquer mensagem (ex.: `olá`).
5. Para saber o seu **chat id**, abra no browser
   `https://api.telegram.org/bot<TOKEN>/getUpdates` e procure `"chat":{"id":123456789`.
   (Alternativa: fale com **@userinfobot**, que lhe diz o seu id.)
   Para enviar para um grupo, adicione o bot ao grupo e use o id do grupo (começa por `-100`).

## 2. Criar o LXC no Proxmox

Um contentor mínimo chega:

- Modelo: **Debian 12** (ou 13) standard
- 1 vCPU, **128–256 MB de RAM**, 0 swap, **2 GB de disco**
- Rede com acesso à Internet (DHCP serve); contentor *unprivileged*

Pela shell do Proxmox (ajuste o ID `120`, o storage e o nome do modelo):

```sh
pveam update
pveam available | grep debian-12-standard
pveam download local debian-12-standard_12.12-1_amd64.tar.zst
pct create 120 local:vztmpl/debian-12-standard_12.12-1_amd64.tar.zst \
  --hostname tap-alerts --cores 1 --memory 256 --swap 0 \
  --rootfs local-lvm:2 --net0 name=eth0,bridge=vmbr0,ip=dhcp \
  --unprivileged 1 --features nesting=1 --onboot 1
pct start 120
pct enter 120
```

## 3. Instalar

Dentro do LXC (como root):

```sh
apt-get update && apt-get install -y curl
curl -fsSL https://raw.githubusercontent.com/CT2HUU/tap-alerts/main/deploy/install.sh | sh
nano /etc/tap-alerts/config.env      # pôr TELEGRAM_BOT_TOKEN e TELEGRAM_CHAT_ID
```

> Se o repositório for privado, o `curl` acima não funciona: copie a pasta para o LXC
> (ex.: `scp -r tap-alerts root@IP:/opt/`) e corra `REPO_URL=... sh /opt/tap-alerts/deploy/install.sh`,
> ou torne o repositório público.

Testar o Telegram e arrancar:

```sh
sudo -u tapalerts sh -c 'set -a; . /etc/tap-alerts/config.env; python3 /opt/tap-alerts/tap_alerts.py --test-telegram'
systemctl start tap-alerts
journalctl -u tap-alerts -f
```

Deve ver `Ciclo: N voos TAP visíveis` a cada minuto.

(O `sudo` pode não vir instalado; em alternativa: `apt-get install -y sudo`, ou
`runuser -u tapalerts -- sh -c '...'`.)

## Atualizar

```sh
git -C /opt/tap-alerts pull && systemctl restart tap-alerts
```

## Configuração

Tudo em `/etc/tap-alerts/config.env` (ver [`config.env.example`](config.env.example)).
Exemplos úteis:

- Seguir também outras companhias: `CALLSIGN_PREFIXES=TAP,RZO` (SATA Azores Airlines) e acrescentar
  as matrículas em `REG_PATTERNS` se não forem `CS-T??`.
- Desligar divergências: `ENABLE_DIVERSION=0`.
- Mudar de fonte: `PROVIDER=adsb.lol`.

Depois de mudar: `systemctl restart tap-alerts`.

## Correr sem instalar (para testar)

```sh
export TELEGRAM_BOT_TOKEN=... TELEGRAM_CHAT_ID=... DATA_DIR=./data
python3 tap_alerts.py --once --debug
```

## Créditos

Dados ADS-B de [airplanes.live](https://airplanes.live), [adsb.lol](https://adsb.lol) e
[adsb.fi](https://adsb.fi); rotas de [adsbdb](https://www.adsbdb.com); aeroportos de
[OurAirports](https://ourairports.com). Considere contribuir com um recetor ADS-B para estas redes.

Licença MIT.
