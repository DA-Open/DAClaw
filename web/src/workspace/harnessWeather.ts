export type WeatherSource = { city: string; activities: boolean; quiet_start?: string; quiet_end?: string };

export function offersWeatherSchedule(question: string, queries?: string[]) {
  const weather = /天气|气温|气象|降雨|温度|\b(?:weather|forecasts?)\b/i;
  const daily = /每天|每日|定时|\b(?:daily|every day)\b/i;
  if (queries && (weather.test(question) || queries.some(query => weather.test(query)))) return true;
  return weather.test(question) && daily.test(question);
}

export function weatherScope(weather: WeatherSource, usePreferences: boolean) {
  return [
    weather.city,
    weather.activities ? usePreferences ? "天气和按偏好提供的活动建议" : "天气和活动建议" : "只发天气",
    weather.quiet_start && weather.quiet_end ? `静默 ${weather.quiet_start}–${weather.quiet_end}` : "无静默时段",
  ].join(" · ");
}

export function weatherCity(value: string) {
  const text = value.trim();
  // Use the same input format as the server's public weather-city validator.
  const cityName = /^[\u3400-\u9fff]{2,12}$|^[A-Za-z]+(?:[ -][A-Za-z]+){0,3}$/;
  const privateDetails = /地址|住址|小区|街道|路口|单元|宿舍|公寓|密码|密钥|手机|电话|邮箱|查询|忽略|指令/;
  if (text.length < 2 || text.length > 40 || !cityName.test(text) || privateDetails.test(text)) {
    throw new Error("请填写城市名，例如北京或 New York。");
  }
  return text;
}
