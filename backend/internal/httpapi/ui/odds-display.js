'use strict';
(function(root){
 const formats=['percentage','decimal','american'];
 let current='percentage';
 try{const saved=root.localStorage?.getItem('bv-odds-format');if(formats.includes(saved))current=saved}catch{}
 function format(value,style=current){
  if(!Number.isFinite(value)||value<=1)return '—';
  if(style==='decimal')return value.toFixed(3);
  if(style==='american')return value>=2?'+'+Math.round((value-1)*100):String(-Math.round(100/(value-1)));
  return (100/value).toFixed(2);
 }
 function depth(leg){
  const level=leg?.levels?.[0];
  const amounts=[level?.odds===leg?.odds?level?.stake:null,leg?.limit].filter(x=>Number.isFinite(x)&&x>=0);
  return amounts.length?Math.min(...amounts):null;
 }
 function odds(value,available){
  const amount=typeof available==='object'?depth(available):available;
  const suffix=value>1&&Number.isFinite(amount)&&amount>=0?' <span class="odds-depth" title="Liquidity / stake limit at this price">($'+amount.toLocaleString('en-AU',{maximumFractionDigits:0})+')</span>':'';
  return '<span data-decimal-odds="'+(Number.isFinite(value)?value:'')+'">'+format(value)+'</span>'+suffix;
 }
 function probability(value){return odds(Number.isFinite(value)&&value>0&&value<1?1/value:null)}
 function set(style){
  current=formats.includes(style)?style:'percentage';
  try{root.localStorage?.setItem('bv-odds-format',current)}catch{}
  root.document?.querySelectorAll('[data-decimal-odds]').forEach(el=>{el.textContent=format(Number(el.dataset.decimalOdds))});
 }
 const api={format,odds,depth,probability,set,get:()=>current};
 if(typeof module!=='undefined')module.exports=api;else root.OddsDisplay=api;
})(globalThis);
