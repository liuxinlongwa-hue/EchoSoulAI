import { astro } from 'iztro';

/**
 * 将 24 小时制的小时转换为 iztro 的时辰索引 (0-12)
 * 0: 早子时 00:00~01:00
 * 1: 丑时 01:00~03:00
 * ...
 * 11: 亥时 21:00~23:00
 * 12: 晚子时 23:00~00:00
 */
function hourToTimeIndex(hour) {
  const h = Number(hour);
  if (h === 0) return 0;
  if (h === 23) return 12;
  return Math.floor((h + 1) / 2);
}

function summarizeStars(stars = []) {
  return stars.map((s) => {
    const parts = [s.name];
    if (s.brightness) parts.push(`(${s.brightness})`);
    if (s.mutagen) parts.push(`[化${s.mutagen}]`);
    return parts.join('');
  });
}

function formatPalace(p) {
  if (!p) return null;
  return {
    name: p.name,
    heavenlyStem: p.heavenlyStem,
    earthlyBranch: p.earthlyBranch,
    isBodyPalace: !!p.isBodyPalace,
    isOriginalPalace: !!p.isOriginalPalace,
    majorStars: summarizeStars(p.majorStars),
    minorStars: summarizeStars(p.minorStars),
    decadal: p.decadal ? `${p.decadal.range[0]}-${p.decadal.range[1]}岁` : '',
  };
}

function formatHoroscopeItem(item, name) {
  if (!item) return null;
  return {
    level: name,
    heavenlyStem: item.heavenlyStem,
    earthlyBranch: item.earthlyBranch,
    palaceName: item.palaceNames ? item.palaceNames[item.index] : '',
    mutagen: item.mutagen || [],
    stars: item.stars ? item.stars.flat().map((s) => s.name) : [],
  };
}

function main() {
  const raw = process.argv[2];
  if (!raw) {
    console.error(JSON.stringify({ error: '缺少输入参数 JSON' }));
    process.exit(1);
  }

  const input = JSON.parse(raw);
  const {
    birthDate,        // 'YYYY-MM-DD'
    birthHour = 12,   // 0-23
    gender = '男',    // '男' | '女'
    calendar = 'solar', // 'solar' | 'lunar'
    targetDate,       // 'YYYY-MM-DD' (optional)
    targetHour,       // 0-23 (optional)
  } = input;

  if (!birthDate) {
    console.error(JSON.stringify({ error: '缺少 birthDate' }));
    process.exit(1);
  }

  const timeIndex = hourToTimeIndex(birthHour);
  const normGender = gender === '女' || gender === 'female' ? '女' : '男';

  const astrolabe =
    calendar === 'lunar'
      ? astro.byLunar(birthDate, timeIndex, normGender, false, true, 'zh-CN')
      : astro.bySolar(birthDate, timeIndex, normGender, true, 'zh-CN');

  const result = {
    basic: {
      gender: astrolabe.gender,
      solarDate: astrolabe.solarDate,
      lunarDate: astrolabe.lunarDate,
      chineseDate: astrolabe.chineseDate, // 四柱八字
      time: astrolabe.time,
      timeRange: astrolabe.timeRange,
      sign: astrolabe.sign,
      zodiac: astrolabe.zodiac,
      earthlyBranchOfSoulPalace: astrolabe.earthlyBranchOfSoulPalace,
      earthlyBranchOfBodyPalace: astrolabe.earthlyBranchOfBodyPalace,
      soul: astrolabe.soul,
      body: astrolabe.body,
      fiveElementsClass: astrolabe.fiveElementsClass,
    },
    palaces: astrolabe.palaces.map(formatPalace),
  };

  if (targetDate) {
    const tHour = targetHour !== undefined && targetHour !== null ? Number(targetHour) : 12;
    const tIndex = hourToTimeIndex(tHour);
    const horoscope = astrolabe.horoscope(targetDate, tIndex);
    result.target = {
      targetDate,
      targetHour: tHour,
      lunarDate: horoscope.lunarDate,
      solarDate: horoscope.solarDate,
      decadal: formatHoroscopeItem(horoscope.decadal, '大限'),
      yearly: formatHoroscopeItem(horoscope.yearly, '流年'),
      monthly: formatHoroscopeItem(horoscope.monthly, '流月'),
      daily: formatHoroscopeItem(horoscope.daily, '流日'),
      hourly: formatHoroscopeItem(horoscope.hourly, '流时'),
    };
  }

  console.log(JSON.stringify(result, null, 2));
}

try {
  main();
} catch (err) {
  console.error(JSON.stringify({ error: err.message || String(err) }));
  process.exit(1);
}
