// 金山文档 AirScript 2.0 共享脚本：按「分表 + 箱号/SO号」动态定位并回写「到港时间」列
// 使用位置：效率 -> 高级开发 -> AirScript脚本编辑器 -> 左侧「文档共享脚本」点击 + 新建并粘贴保存

function colToLetter(colIdx1Based) {
  let n = colIdx1Based;
  let s = "";
  while (n > 0) {
    let rem = (n - 1) % 26;
    s = String.fromCharCode(65 + rem) + s;
    n = Math.floor((n - 1) / 26);
  }
  return s;
}

function normDate(val) {
  if (val === null || val === undefined || val === "") return "";
  if (typeof val === "number" && val >= 42000 && val <= 52000) {
    let ms = Date.UTC(1899, 11, 30) + Math.round(val) * 86400000;
    let d = new Date(ms);
    return d.toISOString().slice(0, 10);
  }
  let s = String(val).trim();
  if (/^\d{5}(\.\d+)?$/.test(s)) {
    let num = Math.round(parseFloat(s));
    if (num >= 42000 && num <= 52000) {
      let ms = Date.UTC(1899, 11, 30) + num * 86400000;
      return new Date(ms).toISOString().slice(0, 10);
    }
  }
  let m = s.match(/(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})/);
  if (m) {
    let y = m[1];
    let mo = m[2].length < 2 ? "0" + m[2] : m[2];
    let da = m[3].length < 2 ? "0" + m[3] : m[3];
    return y + "-" + mo + "-" + da;
  }
  return "";
}

function cleanHeader(v) {
  return String(v === null || v === undefined ? "" : v).replace(/\s+/g, "").trim();
}

function main() {
  const argv = (typeof Context !== "undefined" && Context.argv) ? Context.argv : {};
  const updates = Array.isArray(argv.updates) ? argv.updates : [];
  const cutoffDate = String(argv.cutoff_date || "");

  if (updates.length === 0) {
    const emptyRes = { ok: true, updated_rows: 0, details: [] };
    console.log(JSON.stringify(emptyRes));
    return emptyRes;
  }

  // 按分表归组，每个分表只批量读取一次列数据
  const bySheet = {};
  for (let i = 0; i < updates.length; i++) {
    const u = updates[i];
    if (!u || !u.sheet_name || !u.key || !u.new_eta) continue;
    if (!bySheet[u.sheet_name]) bySheet[u.sheet_name] = [];
    bySheet[u.sheet_name].push(u);
  }

  let totalUpdated = 0;
  const details = [];

  const sheetNames = Object.keys(bySheet);
  for (let si = 0; si < sheetNames.length; si++) {
    const sName = sheetNames[si];
    let sheet = null;
    try {
      sheet = Application.Sheets.Item(sName);
    } catch (e) {
      sheet = null;
    }
    if (!sheet) {
      details.push({ sheet_name: sName, error: "未找到分表" });
      continue;
    }

    // 1. 读取前 5 行 A..Z 识别表头行、箱号/SO列、以及真正的「到港时间」列
    const topVals = sheet.Range("A1:Z5").Value2 || [];
    let headerRow1Based = -1;
    let headers = [];
    const kwSet = {
      "到港时间": 1, "预计到港时间": 1, "柜子": 1, "箱号": 1, "柜号": 1,
      "SO": 1, "SO号": 1, "SO号码": 1, "订舱号": 1, "提单号": 1,
      "运单": 1, "运单号": 1, "用户名": 1, "客户代码": 1
    };

    for (let r = 0; r < topVals.length; r++) {
      const rowArr = topVals[r] || [];
      let hits = 0;
      const cleaned = [];
      for (let c = 0; c < rowArr.length; c++) {
        const h = cleanHeader(rowArr[c]);
        cleaned.push(h);
        if (kwSet[h]) hits++;
      }
      if (hits >= 2) {
        headerRow1Based = r + 1;
        headers = cleaned;
        break;
      }
    }

    if (headerRow1Based < 0) {
      details.push({ sheet_name: sName, error: "未识别到表头行" });
      continue;
    }

    let etaCol1Based = -1;
    const primaryEtaCols = [];
    const fallbackEtaCols = [];
    const keyCols1Based = [];

    for (let c = 0; c < headers.length; c++) {
      const h = headers[c];
      if (!h) continue;
      const hu = h.toUpperCase();
      if (hu.indexOf("EORI") !== -1 || hu.indexOf("VAT") !== -1 || h.indexOf("税号") !== -1) {
        continue;
      }
      if (h === "到港时间" || h === "到港日期" || h === "表内到港时间" || h === "原到港时间") {
        primaryEtaCols.push(c + 1);
      } else if (h === "预计到港时间" || h === "预计到港日期" || h === "预计到港" || hu === "ETA") {
        fallbackEtaCols.push(c + 1);
      }
      if (
        h === "柜子" || h === "箱号" || h === "柜号" || h === "集装箱号" || h === "集装箱" || h === "柜号/箱号" ||
        hu === "CONTAINER" || hu === "CONTAINERNO" ||
        hu === "SO" || hu === "SO号" || hu === "SO号码" || hu === "BOOKING" || hu === "BOOKINGNO" ||
        hu === "BL" || hu === "MBL" || hu === "B/L" ||
        h === "订舱号" || h === "提单号" || h === "主提单号" || h === "船东单号"
      ) {
        keyCols1Based.push(c + 1);
      }
    }

    if (primaryEtaCols.length > 0) {
      etaCol1Based = primaryEtaCols[0];
    } else if (fallbackEtaCols.length > 0) {
      etaCol1Based = fallbackEtaCols[0];
    }

    if (etaCol1Based < 0 || keyCols1Based.length === 0) {
      details.push({ sheet_name: sName, error: "未找到「到港时间」或「柜子/箱号/SO」列" });
      continue;
    }

    const used = sheet.UsedRange;
    const lastRow = Math.min(used.Row + used.Rows.Count - 1, 20000);
    const startRow = headerRow1Based + 1;
    if (lastRow < startRow) continue;

    const etaLetter = colToLetter(etaCol1Based);
    const etaColVals = sheet.Range(etaLetter + startRow + ":" + etaLetter + lastRow).Value2 || [];

    const keyColArrays = [];
    for (let k = 0; k < keyCols1Based.length; k++) {
      const kLetter = colToLetter(keyCols1Based[k]);
      keyColArrays.push(sheet.Range(kLetter + startRow + ":" + kLetter + lastRow).Value2 || []);
    }

    const sheetUpdates = bySheet[sName];
    const rowCount = lastRow - startRow + 1;

    for (let ui = 0; ui < sheetUpdates.length; ui++) {
      const item = sheetUpdates[ui];
      const targetKey = String(item.key).trim().toUpperCase();
      const newEta = String(item.new_eta).trim();
      const oldDates = Array.isArray(item.old_dates) ? item.old_dates : [];
      let itemUpdated = 0;

      for (let idx = 0; idx < rowCount; idx++) {
        let matchedKey = false;
        for (let k = 0; k < keyColArrays.length; k++) {
          const cellRow = keyColArrays[k][idx];
          const rawVal = Array.isArray(cellRow) ? cellRow[0] : cellRow;
          if (rawVal !== null && rawVal !== undefined && rawVal !== "") {
            const cellUpper = String(rawVal).toUpperCase();
            if (cellUpper.indexOf(targetKey) !== -1) {
              matchedKey = true;
              break;
            }
          }
        }
        if (!matchedKey) continue;

        const etaRow = etaColVals[idx];
        const rawEta = Array.isArray(etaRow) ? etaRow[0] : etaRow;
        const curDate = normDate(rawEta);

        // 仅更新当前在途批次（匹配原表日期或晚于截止日期），绝不误改历史归档老记录
        if (oldDates.length > 0) {
          let inOld = false;
          for (let od = 0; od < oldDates.length; od++) {
            if (curDate === oldDates[od]) {
              inOld = true;
              break;
            }
          }
          if (!inOld && cutoffDate && curDate && curDate < cutoffDate) {
            continue;
          }
        } else if (cutoffDate && curDate && curDate < cutoffDate) {
          continue;
        }

        if (curDate === newEta) continue;

        const excelRow = startRow + idx;
        sheet.Range(etaLetter + excelRow).Value2 = newEta;
        itemUpdated++;
        totalUpdated++;
      }

      details.push({
        sheet_name: sName,
        key: targetKey,
        new_eta: newEta,
        updated_rows: itemUpdated
      });
    }
  }

  const res = { ok: true, updated_rows: totalUpdated, details: details };
  console.log(JSON.stringify(res));
  return res;
}

main();
