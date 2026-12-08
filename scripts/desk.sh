#!/bin/sh
# 投递台开关。用法：sh scripts/desk.sh start|stop|status
# 工作区默认 ~/JobBuddy，可用环境变量 JOBBUDDY_HOME 换。
SKILL="$(cd "$(dirname "$0")/.." && pwd)"
HOME_DIR="${JOBBUDDY_HOME:-$HOME/JobBuddy}"
PORT="$(python3 -I -c "import json,sys;print(json.load(open(sys.argv[1])).get('port',8799))" "$HOME_DIR/profile.json" 2>/dev/null || echo 8799)"
case "$1" in
  start)
    if curl -sf -o /dev/null "http://127.0.0.1:$PORT/api/profile"; then echo "已经在运行：http://127.0.0.1:$PORT"; exit 0; fi
    [ -f "$HOME_DIR/profile.json" ] || { echo "还没有工作区，先运行：python3 -I $SKILL/scripts/init_workspace.py"; exit 1; }
    cd "$HOME_DIR" && JOBBUDDY_HOME="$HOME_DIR" nohup python3 -I "$SKILL/app/server.py" > "$HOME_DIR/data/server.log" 2>&1 &
    sleep 2
    curl -sf -o /dev/null "http://127.0.0.1:$PORT/api/profile" && echo "已启动：http://127.0.0.1:$PORT" || { echo "没启动成功，日志："; tail -20 "$HOME_DIR/data/server.log"; exit 1; }
    ;;
  stop)
    pkill -f "$SKILL/app/server.py" && echo "已停止" || echo "本来就没在运行"
    ;;
  status)
    curl -sf -o /dev/null "http://127.0.0.1:$PORT/api/profile" && echo "运行中：http://127.0.0.1:$PORT  工作区：$HOME_DIR" || echo "没在运行"
    ;;
  *)
    echo "用法：sh $0 start|stop|status"
    ;;
esac
