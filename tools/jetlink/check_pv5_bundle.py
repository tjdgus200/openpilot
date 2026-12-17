"""PC-only verification/rendering of the exact selected PV5 archive, offline.

Requires pytest/numpy/pycapnp/Pillow/raylib plus an available native graphics
context (Xvfb/Mesa on headless Linux). Does not contact a device or download data.
"""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[2]

# Executes in a child with only the extracted package on its source import path.
PROBE = '''
import ast,base64,json,sys,time
from pathlib import Path
from dataclasses import replace
from unittest.mock import patch
import server,hud,hud_health,hud_protocol,boot_status
from model_pin import read_spec
from cluster_live import OpenpilotLiveSource,standby_state
from cluster_models import ClusterAlert,TripReportState
from openpilot.cereal import log
from openpilot.common.hud_driving_feedback import (
 DRIVING_NOTICE_TEXT, DRIVING_POPUP_MOTION_SECONDS, DRIVING_POPUP_REPEAT_SECONDS, LeadBrakeSample,
)
from openpilot.selfdrive.carrot import signal_mode
from openpilot.common.performance_diagnostics import ENABLED
assert not ENABLED and not server.PERF_DIAGNOSTICS
# Check the packaged lifecycle watcher itself, not a checkout replacement.
from types import SimpleNamespace
from hud_rate import PARAM,RATES,selection
main_ast=next(n for n in ast.parse(Path(hud.__file__).read_text(encoding='utf-8')).body
              if isinstance(n,ast.FunctionDef) and n.name=='main')
watch_ast=next(n for n in main_ast.body if isinstance(n,ast.ClassDef) and n.name=='QualityWatch')
choice=[2]
watch_env={'settings':SimpleNamespace(get_int=lambda _:choice[0]),'PARAM':PARAM,
 'selection':selection,'override':None,'requested':2,'dashboard_ready':lambda:False}
exec(compile(ast.Module(body=[watch_ast],type_ignores=[]),hud.__file__,'exec'),watch_env)
assert watch_env['QualityWatch']().read()==0
choice[0]=3
assert watch_env['QualityWatch']().read()==1
record=json.loads(Path(sys.argv[1]).read_text())
def add_event(name,event):
 record['events'][name]=base64.b64encode(event.to_bytes()).decode()
 record['received'][name]=record['sent']
 record['mono'][name]=int(record['sent']*1e9)
 record['valid'][name]=record['alive'][name]=True
with log.Event.from_bytes(base64.b64decode(record['events']['carState'])) as event:
 car_event=event.as_builder()
car_event.carState.canValid=True
car_event.carState.gearShifter='drive'
add_event('carState',car_event)
with log.Event.from_bytes(base64.b64decode(record['events']['modelV2'])) as event:
 model_event=event.as_builder()
model_event.modelV2.meta.laneChangeState='laneChangeStarting'
model_event.modelV2.meta.laneChangeDirection='left'
model_event.modelV2.frameDropStats={'valid':True,'count':3,'windowEndMonoTime':int((record['sent']-.5)*1e9)}
add_event('modelV2',model_event)
add_event('carParams',log.Event.new_message(carParams={'carFingerprint':'KIA_PV5'}))
add_event('radarState',log.Event.new_message(radarState={'leadCutInRisk':{'status':True,'radar':True,'dRel':18.}}))
hud.read_snapshot=lambda:(time.monotonic(),record)
hud_protocol.read_snapshot=hud.read_snapshot
remote=hud.RemoteSubMaster(list(record['events']))
remote.update()
source=object.__new__(OpenpilotLiveSource)
source.sm,source.params=remote,None
source._next_egpu_param_read_t=float('inf')
source._max_lateral_accel,source._energy_gauge_label=3.,'battery'
source._carrot_navi_media=None
source._current_carrot_navi=lambda _:None
source._live_cluster_alert=lambda *_:None
state=source._with_live_hud_state(replace(standby_state(),speed_kph=72.,gear_text='D'))
assert state.pv5_lane_center_status=='correcting'
with log.Event.from_bytes(base64.b64decode(record['events']['controlsState'])) as event:
 expected_fraction=event.controlsState.pv5LaneCenterFraction
assert 0<expected_fraction<=1 and abs(state.pv5_lane_center_fraction-expected_fraction)<1e-6
assert abs(state.left_lane_probability-.99)<1e-6 and abs(state.right_lane_probability-.99)<1e-6
assert state.steering_output_normalized is not None
assert state.driving_notices==('laneChange',)  # PV5 risk-only cut-in banners are retired.
assert state.driving_lane_change_direction=='left'
notices=state.driving_notices
state=replace(state,driving_notices=())
assert boot_status.model_name(read_spec(server.ROOT)['sha256'])!='--'
hud_health._fresh=lambda *_:{'severity':'ok','thermal_severity':'ok','temp_c':59.,'power_w':12.4}
signal_mode.signal_mode=lambda:0
ui=hud_health.HealthRenderer(theme_mode='dark',screen_mode=8)
ui._host_metrics=lambda:{'timing':{'window_s':10.,'count':200,'last_frame_age_s':.1,
 'yolo_finished_s':time.perf_counter(),'yolo_ms':3.2,
 'lane_finished_s':time.perf_counter(),'lane_gpu_ms':7.3,
 'infer_ms':{'mean':25.,'p99':28.,'max':31.},'server_ms':{'mean':27.,'p99':30.,'max':33.}}}
lines={}
segments_drawn={}
draw=ui._draw_runtime_line
def capture(segments,*layout):
 lines[layout[-1]]=''.join(text for text,_ in segments)
 segments_drawn[layout[-1]]=segments
 draw(segments,*layout)
ui._draw_runtime_line=capture
try:
 ui.open(hidden=True)
 static_camera_texture_id=ui._camera_static_texture.id
 assert static_camera_texture_id>0
 assert ui._telemetry_font is not None
 assert ui._telemetry_font.texture.id!=hud_health.rl.get_font_default().texture.id
 ui.render_to_file(state,Path(sys.argv[2]))
 assert lines['infer']=='JETSON TRT 10s AVG:25.0 P99:28.0 MAX:31.0 ms'
 assert 'comma-infer' not in lines
 assert sum(ui._runtime_line_layouts['infer'][2]) < 520
 assert ui._runtime_line_layouts['infer'][1]==18  # keep readable text, no title overlap
 from cluster_config import CLUSTER_SCREEN_MODE_BATTERY, CLUSTER_SCREEN_MODE_NAV_MODEL
 from hud_runtime_stats import NORMAL,CAUTION,HIGH
 ui.set_screen_mode(CLUSTER_SCREEN_MODE_NAV_MODEL)
 lines.clear()
 ui.render_to_file(state,Path(sys.argv[2]).with_name('hud-diagnostics.png'))
 assert lines['infer']=='JETSON TRT 10s AVG:25.0 P99:28.0 MAX:31.0 ms'
 assert lines['comma-infer']=='YOLO 3.2 ms | LANE 7.3 ms | COMMA 40.0 ms | DROP 1s:3'
 assert sum(ui._runtime_line_layouts['comma-infer'][2]) < 520
 assert ui._runtime_line_layouts['comma-infer'][1]==18
 for ms,color,suffix,loss in ((40.,NORMAL,'white',0),(42.,CAUTION,'orange',2),(44.,HIGH,'red',3)):
  model_event.modelV2.modelExecutionTime=ms/1000
  model_event.modelV2.frameDropStats.count=loss
  add_event('modelV2',model_event)
  ui._next_model_call=0.
  ui.render_to_file(state,Path(sys.argv[2]).with_name('hud-ms-'+suffix+'.png'))
  assert ('COMMA '+format(ms,'.1f')+' ms',color) in segments_drawn['comma-infer']
  assert ('DROP 1s:',NORMAL) in segments_drawn['comma-infer']
  assert (str(loss),NORMAL if loss == 0 else HIGH) in segments_drawn['comma-infer']
 model_event.modelV2.modelExecutionTime=.04
 model_event.modelV2.frameDropStats.count=3
 add_event('modelV2',model_event)
 ui._next_model_call=0.
 ui.set_screen_mode(CLUSTER_SCREEN_MODE_BATTERY)
 # Real fonts and both panel positions: large max/min values remain separate
 # at signed/extreme/missing values, with the smaller delta below.
 from cluster_battery import packet_from_metrics,panel_labels,remote_panel,battery_temperature_color
 battery_draw=ui._draw_text
 temperature_texts=[]
 def capture_temperature(text,*args,**kwargs):
  temperature_texts.append((text,args,kwargs))
  return battery_draw(text,*args,**kwargs)
 ui._draw_text=capture_temperature
 for language in ('ko','en'):
  ui.set_display_preferences(language,True)
  for layout in (0,1):
   ui.set_panel_layout(layout)
   coolant_heading='배터리 냉각수 온도' if language=='ko' else 'Battery coolant temp.'
   for maximum,minimum,outlet in ((36.,28.,7.),(0.,-10.,None),(30.,10.,7.),(9.,5.,7.),(34.,31.,7.),
                                  (4.,-10.,7.),(130.,-50.,127.),(None,28.,0.),(None,None,None)):
    metrics={'soc_percent':(77.,record['sent'])}
    for key,value in (('max_temp_c',maximum),('min_temp_c',minimum),('coolant_inlet_c',maximum),
                      ('coolant_temp_b_c',outlet)):
     if value is not None:
      metrics[key]=(value,record['sent'])
    # Each row is an independent cold start, not a dropout following the prior row.
    ui._can_session=None
    record['battery_hud']=packet_from_metrics(metrics,record['sent'])
    temperature_texts.clear()
    path=Path(sys.argv[2]).with_name('hud-battery-temperature-check.png')
    if language=='ko' and layout==0 and maximum==36.:
     path=path.with_name('hud-battery-temperatures.png')
    ui.render_to_file(state,path)
    values=[(text,args,kwargs) for text,args,kwargs in temperature_texts
            if args[1:3]==(121,66) and (text.endswith('°C') or text=='|')]
    assert len(values)==3 and all(kwargs.get('anchor')=='center' for _,_,kwargs in values)
    assert values[0][1][3]==battery_temperature_color(maximum)
    assert values[2][1][3]==battery_temperature_color(minimum)
    coolant=[(text,args,kwargs) for text,args,kwargs in temperature_texts if args[1:3]==(231,26)]
    channel_a_text=f'In {maximum:.0f}°C' if maximum is not None else 'In --°C'
    channel_b_text=f'Out {outlet:.0f}°C' if outlet is not None else 'Out --°C'
    assert [entry[0] for entry in coolant]==['|',channel_a_text,channel_b_text]
    assert coolant[1][1][3]==battery_temperature_color(maximum)
    assert coolant[2][1][3]==battery_temperature_color(outlet)
    assert all(entry[2].get('anchor')=='right' for entry in coolant[1:])
    coolant_label=next(entry for entry in temperature_texts if entry[0]==coolant_heading and entry[1][1:3]==(231,20))
    spans=[]
    for text,args,kwargs in (coolant_label,coolant[1],coolant[0],coolant[2]):
     width=ui._measure_text(text,args[2],max(1.,args[2]*.02),ui._font_for_text(text))[0]
     anchor=kwargs.get('anchor')
     left=args[0]-width if anchor=='right' else args[0]-width/2 if anchor=='center' else args[0]
     spans.append((left,left+width))
    assert all(a[1]<b[0] for a,b in zip(spans,spans[1:])), spans
    boxes=[]
    for text,args,kwargs in values:
     width=ui._measure_text(text,args[2])[0]
     boxes.append((args[0]-width/2,args[0]+width/2))
    assert boxes[0][1]<boxes[1][0] and boxes[1][1]<boxes[2][0]
    left=ui._information_panel_x(hud_health.NAVI_LIVE_PANEL_X)
    assert left+24<boxes[0][0] and boxes[2][1]<left+hud_health.NAVI_LIVE_PANEL_W-24
    labels=panel_labels(remote_panel(hud.read_snapshot(),time.monotonic()),language)
    assert any(text==labels['minimum'] and args[1:3]==(76,22) for text,args,_ in temperature_texts)
    detail=next((text,args) for text,args,_ in temperature_texts if text.startswith(labels['spread']+' '))
    assert detail[1][1:3]==(169,20)
    assert values[1][1][0]<detail[1][0]<values[2][1][0]
    usage=next((text,args,kwargs) for text,args,kwargs in temperature_texts if args[1:3]==(169,28))
    assert usage[2].get('anchor')=='right'
    assert usage[1][0] <= left+hud_health.NAVI_LIVE_PANEL_W*.30
    assert usage[1][0]+24<boxes[0][0] and usage[1][0]+40<detail[1][0]
 ui.set_display_preferences('ko',True)
 ui.set_panel_layout(0)
 ui.set_theme_mode('light')
 record['battery_hud']=packet_from_metrics({'soc_percent':(77.,record['sent']),
     'max_temp_c':(36.,record['sent']),'min_temp_c':(28.,record['sent']),
     'coolant_inlet_c':(9.,record['sent']),'coolant_temp_b_c':(36.,record['sent'])},record['sent'])
 light_temperature_path=Path(sys.argv[2]).with_name('hud-battery-temperatures-light.png')
 ui.render_to_file(state,light_temperature_path)
 from PIL import Image
 assert Image.open(light_temperature_path).convert('RGB').getpixel((1420,95))==(18,23,29)
 assert Image.open(light_temperature_path).convert('RGB').getpixel((1800,220))==(18,23,29)
 ui.set_theme_mode('dark')
 # Native capture of the drive and Park charts through HealthRenderer. Feed
 # the regular aged battery packet and synthetic, elapsed trip history.
 cells=[3.90]*108
 cells[40],cells[83]=3.82,3.96
 sensors=[15.5]*15
 sensors[6]=sensors[11]=17.5
 chart_metrics={'cell_voltages_v':(cells,record['sent']),
     'module_temps_c':(sensors,record['sent']), 'soc_percent':(77.,record['sent']),
     'max_temp_c':(29.,record['sent']), 'min_temp_c':(23.,record['sent']),
     'dc_charge_80_min':(37.,record['sent']), 'pack_power_kw':(-30.5,record['sent']),
     'can_pack_power_kw':(+15.2964,record['sent']), 'can_soc_2fa_percent':(77.5,record['sent']),
     'can_soc_235_percent':(76.1,record['sent'])}
 record['battery_hud']=packet_from_metrics(chart_metrics,record['sent'])
 def assert_can_readouts(png,soc_235,power,source='CAN',parked=False,is_real_pv5=False):
  with Image.open(png) as frame:
   rgb=frame.convert('RGB')
  def visible(left,right,y):
   # Check the actual screenshot after diagnostics and other overlays have drawn.
   crop=rgb.crop((int(left*ui.width/1920),int((y-8)*ui.height/480),
                  int(right*ui.width/1920)+1,int((y+8)*ui.height/480)+1))
   return sum(count for count,pixel in crop.getcolors(crop.width*crop.height) if max(pixel)>100)>12
  def observed(text,y):
   return next((args for shown,args,kwargs in temperature_texts if shown==text and args[1]==y),None)
  panel_left=ui._information_panel_x(hud_health.NAVI_LIVE_PANEL_X)
  temperature_left=panel_left+hud_health.NAVI_LIVE_PANEL_W*.36
  identifier='배터리 잔량' if ui.language=='ko' else 'Battery SOC'
  label=observed(identifier,76)
  digits,digits_anchor=next((args,kwargs.get('anchor')) for shown,args,kwargs in temperature_texts
                            if shown==soc_235 and args[1]==121)
  temperature,temperature_args=next((shown,args) for shown,args,_ in temperature_texts
                                    if shown.endswith('°C') and args[1]==121)
  assert label and digits_anchor=='right'
  assert digits[2]==temperature_args[2]==66
  label_width,label_height=ui._measure_text(identifier,label[2])
  label_end=label[0]+label_width
  value_width,value_height=ui._measure_text(soc_235,digits[2])
  value_start=digits[0]-value_width
  temperature_start=temperature_args[0]-ui._measure_text(temperature,temperature_args[2])[0]/2
  assert panel_left<label[0]<label_end<temperature_left
  assert panel_left+24<=value_start<digits[0]<temperature_left<temperature_start
  usage,=[args for _,args,_ in temperature_texts if args[1:3]==(169,28)]
  usage_top=usage[1]-ui._measure_text('0%',usage[2])[1]/2
  assert label[1]+label_height/2<digits[1]-value_height/2<digits[1]+value_height/2<usage_top
  assert visible(label[0],label_end,76) and visible(value_start,digits[0],121)
  assert not any(text.startswith('CAN SOC ') for text,_,_ in temperature_texts)
  power_y=201
  if parked:
   power_y=230 if is_real_pv5 else 219
  power_args=observed(power,power_y)
  label_text = ('전력 사용량' if ui.language=='ko' else 'Pack power usage') if source=='CAN' else (
      'OBD 전체 회생 전력' if ui.language=='ko' else 'OBD Total regeneration')
  label_args=observed(label_text,power_y)
  assert power_args and label_args
  assert label_args[0]+ui._measure_text(label_text,label_args[2])[0]+8 < power_args[0]-ui._measure_text(power,power_args[2])[0]
  if source=='CAN':
   assert observed('-30.5 kW',power_y) is None
 def capture_chart(chart_state,fname,lowest_slot,voltage_summary):
  temperature_texts.clear()
  png=Path(sys.argv[2]).with_name(fname)
  with patch.object(hud_health.rl,'draw_triangle_strip',wraps=hud_health.rl.draw_triangle_strip) as strip:
   ui.render_to_file(chart_state,png)
  profile_calls=[call for call in strip.call_args_list if call.args[1]==216]
  assert len(profile_calls)==1
  assert_can_readouts(png,'76.1%','15.3 kW',parked=True,is_real_pv5=chart_state.is_real_pv5)
  assert not any(text in ('77%', '77.5%') and args[1]==121 for text,args,_ in temperature_texts)
  ko=ui.language=='ko'
  chart_title='108셀 전압 · 중앙값 기준 (mV)' if ko else '108-cell voltage vs. median (mV)'
  sensor_summary='15센서 중앙 15.5°C · 최고 T07 17.5°C' if ko else '15 med. 15.5°C / Max T07 17.5°C'
  chart_titles=[args for text,args,_ in temperature_texts if text==chart_title]
  header,=chart_titles
  assert header[1]==222
  assert not any(text in ('주행 중 배터리 잔량 (%)','Trip battery SOC (%)') for text,_,_ in temperature_texts)
  voltage_args,=[args for text,args,_ in temperature_texts if text==voltage_summary]
  title_end=header[0]+ui._measure_text(chart_title,header[2])[0]
  summary_start=voltage_args[0]-ui._measure_text(voltage_summary,voltage_args[2])[0]
  assert title_end+8<=summary_start
  sensor_args,=[args for text,args,_ in temperature_texts if text==sensor_summary]
  usage,=[args for _,args,_ in temperature_texts if args[1:3]==(169,28)]
  separator,=[args for text,args,_ in temperature_texts if text=='|' and args[1:3]==(121,66)]
  half_width=ui._measure_text(sensor_summary,sensor_args[2])[0]*.5
  assert usage[0]+5<sensor_args[0]-half_width and sensor_args[0]+half_width+6<separator[0]
  assert all('80%' not in text for text,_,_ in temperature_texts)
  points=profile_calls[0].args[0]
  i=(lowest_slot-1)*2
  marker=(round((points[i].x+points[i+1].x)/2*ui.width/1920),
          round((points[i].y+points[i+1].y)/2*ui.height/480))
  assert Image.open(png).convert('RGB').getpixel(marker)==(255,196,79)
 trip_history=((0.,81.5),(60.,81.15),(120.,80.1),(180.,79.85),(240.,79.3),(300.,78.9),
               (360.,None),(420.,78.5),(480.,78.64),(540.,78.),(600.,77.5),
               (660.,76.7),(720.,76.1))
 drive=replace(state,trip_report=TripReportState(soc_history=trip_history,soc_elapsed_s=720.))
 def capture_trip_chart(chart_state, filename, waiting=False):
  temperature_texts.clear()
  png=Path(sys.argv[2]).with_name(filename)
  with patch.object(hud_health.rl,'draw_triangle_strip',wraps=hud_health.rl.draw_triangle_strip) as strip:
   ui.render_to_file(chart_state,png)
  assert not any(call.args[1]==216 for call in strip.call_args_list)
  assert_can_readouts(png,'76.1%','15.3 kW')
  chart_title='주행 중 배터리 잔량 (%)' if ui.language=='ko' else 'Trip battery SOC (%)'
  axis_title='주행 경과 (분:초)' if ui.language=='ko' else 'Elapsed trip (min:sec)'
  waiting_title='배터리 잔량 기록 수신 대기' if ui.language=='ko' else 'Waiting for trip SOC'
  labels={text for text,_,_ in temperature_texts}
  assert chart_title in labels and axis_title in labels
  assert (waiting_title in labels)==waiting
  assert not any('108셀 전압' in text or '108-cell voltage' in text for text in labels)
  title,summary=[(text,args) for text,args,_ in temperature_texts if args[1]==286]
  assert title[0]==chart_title
  title_end=title[1][0]+ui._measure_text(title[0],title[1][2])[0]
  summary_start=summary[1][0]-ui._measure_text(summary[0],summary[1][2])[0]
  assert title_end+8 <= summary_start
  panel_x=ui._information_panel_x(hud_health.NAVI_LIVE_PANEL_X)
  blue=(90,220,245)
  with Image.open(png) as frame:
   rgb=frame.convert('RGB')
  sx,sy=ui.width/1920.,ui.height/480.
  columns={x for x in range(round((panel_x+24)*sx),round((panel_x+hud_health.NAVI_LIVE_PANEL_W-24)*sx))
          if any(rgb.getpixel((x,y))==blue for y in range(round(308*sy),round(408*sy)))}
  if waiting:
   assert not columns
   return
  assert {'0:00','12:00','75%','80%','85%'}<=labels
  assert columns and min(columns)<(panel_x+150)*sx
  assert max(columns)>(panel_x+hud_health.NAVI_LIVE_PANEL_W-100)*sx
  middle=(min(columns)+max(columns))//2
  assert not any(x in columns for x in range(middle-5,middle+6)) # no bridge across missing SOC
 ui._trip_soc.initial=trip_history[0][1]
 capture_trip_chart(drive,'hud-trip-soc-driving.png')
 capture_trip_chart(state,'hud-trip-soc-waiting.png',waiting=True)
 ui.set_display_preferences('en',True)
 ui.set_panel_layout(1)
 capture_trip_chart(drive,'hud-trip-soc-driving-en.png')
 car_event.carState.gearShifter='park'
 car_event.carState.vEgo=car_event.carState.vEgoRaw=0.
 add_event('carState',car_event)
 parked=replace(drive,speed_kph=0.,gear_text='P',pv5_hud_gear='P')
 ui.set_panel_layout(1)
 capture_chart(parked,'hud-cell-profile-stationary-en.png',41,'Min #041 3.820 V / Max-min 140 mV')
 tied=[2.]*107+[4.5]
 record['battery_hud']=packet_from_metrics(chart_metrics|{'cell_voltages_v':(tied,record['sent'])},record['sent'])
 capture_chart(parked,'hud-cell-profile-tied-en.png',1,'Min #001 (+106 tied) 2.000 V / Max-min 2500 mV')
 record['battery_hud']=packet_from_metrics(chart_metrics,record['sent'])
 ui.set_display_preferences('ko',True)
 capture_chart(parked,'hud-cell-profile-stationary.png',41,'최저 #041 3.820 V · 최대-최소 140 mV')
 assert any(text.startswith('P   타이어 좌/우') for text,_,_ in temperature_texts)
 assert any(text.startswith('온도 센서 15개') for text,_,_ in temperature_texts)
 assert {'T01  15.5°C','T07  17.5°C','T12  17.5°C'}<={text for text,_,_ in temperature_texts}
 ui.set_panel_layout(0)
 for wire_values,stamp in ((cells[:-1]+[None],record['sent']), (cells,record['sent']-60.001)):
  temperature_texts.clear()
  record['battery_hud']=packet_from_metrics(chart_metrics|{'cell_voltages_v':(wire_values,stamp),
      'module_temps_c':(sensors[:-1]+[None],stamp)},record['sent'])
  with patch.object(hud_health.rl,'draw_triangle_strip',wraps=hud_health.rl.draw_triangle_strip) as strip:
   ui.render_to_file(parked,Path(sys.argv[2]).with_name('hud-cell-profile-unavailable.png'))
  assert not any(call.args[1]==216 for call in strip.call_args_list)
  assert any(text=='최저 -- · 최대-최소 -- mV' for text,_,_ in temperature_texts)
  assert any(text=='15센서 요약 --' for text,_,_ in temperature_texts)
 car_event.carState.gearShifter='drive'
 car_event.carState.vEgo=car_event.carState.vEgoRaw=state.speed_kph/3.6
 add_event('carState',car_event)
 temperature_texts.clear()
 record['battery_hud']=packet_from_metrics(chart_metrics|{'can_pack_power_kw':(-0.0001,record['sent']),
     'can_soc_235_percent':(76.53125,record['sent']), 'soc_percent':(77.125,record['sent']),
     'can_soc_2fa_percent':(77.5,record['sent']-.501)},record['sent'])
 partial_png=Path(sys.argv[2]).with_name('hud-can-battery-partial.png')
 ui.render_to_file(state,partial_png)
 assert_can_readouts(partial_png,'76.53%','0 kW')
 assert not any(text=='77.125%' and args[1]==121 for text,args,_ in temperature_texts)
 temperature_texts.clear()
 can_estimates=record['battery_hud']['can_estimates']
 can_estimates['can_pack_power_kw']['age_s']=.501
 can_estimates['can_soc_235_percent']['age_s']=.501
 expired_png=Path(sys.argv[2]).with_name('hud-can-battery-expired.png')
 ui.render_to_file(state,expired_png)
 assert_can_readouts(expired_png,'--%','-30.5 kW',source='OBD')
 record.pop('battery_hud',None)
 ui._draw_text=battery_draw
 # A telemetry gap is an in-place unavailable dashboard, never a panel reopen.
 window_font=ui._telemetry_font.texture.id
 draw_text=ui._draw_text
 draw_stroke=ui._draw_text_with_stroke
 gap_text=[]
 def gap_draw(text,*args,**kwargs):
  gap_text.append(text)
  return draw_text(text,*args,**kwargs)
 def gap_stroke(text,*args,**kwargs):
  gap_text.append(text)
  return draw_stroke(text,*args,**kwargs)
 ui._draw_text=gap_draw
 ui._draw_text_with_stroke=gap_stroke
 saved_snapshot=hud.read_snapshot
 for gap in (.6,2.1,10.):
  hud.read_snapshot=hud_protocol.read_snapshot=lambda:None
  remote.update()
  assert not any(remote.alive.values()) and not any(remote.valid.values())
  gap_text.clear()
  with patch('time.monotonic',return_value=record['sent']+gap):
   ui.render_to_file(standby_state(),Path(sys.argv[2]).with_name('hud-gap.png'))
  assert ui._window_open and ui._telemetry_font.texture.id==window_font
  assert not ui._vehicle_data_current and '--' in gap_text
  assert any('Waiting for comma data' in text or '콤마 데이터 연결 대기' in text for text in gap_text)
 hud.read_snapshot=hud_protocol.read_snapshot=saved_snapshot
 ui._draw_text=draw_text
 ui._draw_text_with_stroke=draw_stroke
 ui.render_to_file(state,Path(sys.argv[2]))
 assert ui._vehicle_data_current and ui._window_open
 from PIL import Image
 picture=Image.open(sys.argv[2]).convert('RGB')
 assert picture.size==(1920,480) and len(picture.getcolors(1000000))>50
 popup_path=Path(sys.argv[2]).with_name('hud-popup.png')
 popup=replace(state,deceleration_banner='방지턱 감속',steering_warning=1)
 anchor=(340,148)
 ui.render_to_file(popup,popup_path)
 assert Image.open(popup_path).convert('RGB').getpixel(anchor)!=(77,46,9)
 ui._popup_slide.top(time.monotonic()-1.,82,76,urgent=True)
 ui.render_to_file(popup,popup_path)
 assert Image.open(popup_path).convert('RGB').getpixel(anchor)==(77,46,9)
 ui._popup_slide.reset()
 ui.render_to_file(replace(popup,steering_warning=2),popup_path)
 assert Image.open(popup_path).convert('RGB').getpixel(anchor)==(156,18,27)
 ui.render_to_file(replace(popup,steering_warning=2,alert=ClusterAlert('Vehicle warning',size=2)),popup_path)
 assert Image.open(popup_path).convert('RGB').getpixel(anchor)!=(156,18,27)
 ui._popup_slide.reset()
 ui.render_to_file(replace(popup,steering_warning=3),popup_path)
 assert Image.open(popup_path).convert('RGB').getpixel(anchor)==(156,18,27)
 assert ui._popup_slide._popup.warning==3
 assert '조향각 한계' in ui._popup_slide._popup.text
 ui.render_to_file(replace(popup,steering_warning=3,alert=ClusterAlert('Vehicle warning',size=2)),popup_path)
 assert Image.open(popup_path).convert('RGB').getpixel(anchor)!=(156,18,27)
 ui.render_to_file(replace(state,deceleration_banner='방지턱 감속'),popup_path)
 ui._popup_slide.top(time.monotonic()-1.,82,76,urgent=True)
 ui.render_to_file(replace(state,deceleration_banner='방지턱 감속'),popup_path)
 pixel=Image.open(popup_path).convert('RGB').getpixel(anchor)
 assert max(abs(a-b) for a,b in zip(pixel,(31,70,143),strict=True))<=2
 texts=[]
 draw_text=ui._draw_text_with_stroke
 def capture_text(text,*args,**kwargs):
  texts.append(text)
  draw_text(text,*args,**kwargs)
 ui._draw_text_with_stroke=capture_text
 draw_plain_text=ui._draw_text
 def capture_plain_text(text,*args,**kwargs):
  texts.append(text)
  draw_plain_text(text,*args,**kwargs)
 ui._draw_text=capture_plain_text
 ui.render_to_file(replace(state,driving_notices=notices),popup_path)
 assert not any('차선 보정' in text or 'Edge ' in text or '중앙 보정' in text for text in texts)
 assert 'D' in texts or 'km/h' in texts
 assert DRIVING_NOTICE_TEXT['laneChange'] in texts and DRIVING_NOTICE_TEXT['cutin'] not in texts
 ui._popup_slide.reset()
 ui.render_to_file(replace(state,alert=ClusterAlert('차량 끼어듦 감지됨',size=1,status=0,
                        alert_type='radarCutin/warning')),popup_path)
 assert '차량 끼어듦 감지됨' in texts
 for stage in ('cutinTrack','cutinBrake'):
  ui._driving_notices.reset()
  ui._popup_slide.reset()
  stage_state=replace(state,driving_notices=(stage,))
  with patch('time.monotonic',return_value=1000.):
   ui.render_to_file(stage_state,popup_path)
  texts.clear()
  with patch('time.monotonic',return_value=1000.2):
   ui.render_to_file(stage_state,popup_path)
  assert all(line in texts for line in DRIVING_NOTICE_TEXT[stage].splitlines())
 ui._driving_notices.reset()
 ui._popup_slide.reset()
 texts.clear()
 ui.render_to_file(replace(state,driving_notices=('laneChange',)),popup_path)
 assert DRIVING_NOTICE_TEXT['laneChange'] in texts
 ui._driving_notices.reset()
 ui._popup_slide.reset()
 lane_state=replace(state,driving_notices=('laneChange',))
 for now in (1000.,1000.3,1003.,1030.):
  texts.clear()
  with patch('time.monotonic',return_value=now):
   ui.render_to_file(lane_state,popup_path)
  assert DRIVING_NOTICE_TEXT['laneChange'] in texts
  if now>1000.:
   with Image.open(popup_path) as frame:
    assert frame.convert('RGB').getpixel(anchor)==(7,89,86)
 for now,visible in ((1030.1,True),(1030.21,True),(1030.33,False)):
  texts.clear()
  with patch('time.monotonic',return_value=now):
   ui.render_to_file(state,popup_path)
  assert (DRIVING_NOTICE_TEXT['laneChange'] in texts)==visible
 camera_path=popup_path.with_name('hud-camera-decel.png')
 camera_title='과속카메라 단속 50 km/h 감속 중'
 for name,payload in (
  ('carrotMan',{'desiredSource':'cam','desiredSpeed':60,'decelCameraTargetKph':50,'decelCameraDistanceM':250}),
  ('carControl',{'longActive':True}),('longitudinalPlan',{'cruiseTarget':60.,'aTarget':-.2}),
 ):
  add_event(name,log.Event.new_message(**{name:payload}))
 remote=hud.RemoteSubMaster(list(record['events']))
 remote.update()
 source.sm=remote
 cruise=replace(standby_state(),speed_kph=72.,gear_text='D',cruise_kph=80.,cruise_display_state='engaged')
 braking=source._with_live_hud_state(cruise)
 assert braking.deceleration_banner==camera_title+'\\n250 m 남음'
 assert ui._measure_text(camera_title,40)[0] < 620
 ui._driving_notices.reset()
 ui._popup_slide.reset()
 ui._popup_slide.top(time.monotonic()-1.,82,112,urgent=True)
 texts.clear()
 ui.render_to_file(replace(braking,driving_notices=()),camera_path)
 assert camera_title in texts
 with Image.open(camera_path) as camera:
  rgb=camera.convert('RGB')
  assert max(abs(a-b) for a,b in zip(rgb.getpixel((315,175)),(31,70,143),strict=True))<=2
  assert (177,220,255) in rgb.crop((150,100,255,176)).getdata()
 assert DRIVING_POPUP_MOTION_SECONDS==1. and DRIVING_POPUP_REPEAT_SECONDS==2.5
 assert ui._camera_static_texture.id>0
 assert ui._notice_static_texture.id>0
 assert (ui._notice_static_texture.width,ui._notice_static_texture.height)==(128,480)
 notice_texture_id=ui._notice_static_texture.id
 assert (ui._camera_static_texture.width,ui._camera_static_texture.height)==(128,96)
 ui._popup_slide.reset()
 ui._driving_notices.reset()
 repeat_frames=[]
 for now in (1000.,1001.,1002.2,1004.7):
  with patch('time.monotonic',return_value=now):
   ui.render_to_file(replace(braking,driving_notices=()),camera_path)
  if now>1000.:
   with Image.open(camera_path) as camera:
    repeat_frames.append(camera.convert('RGB').crop((150,100,255,176)).tobytes())
 assert repeat_frames[0]==repeat_frames[1]==repeat_frames[2]
 assert ui._camera_static_texture.id==static_camera_texture_id
 assert ui._popup_slide._motion_enter==ui._popup_slide._motion_repeat==()
 ui._popup_slide.reset()
 ui._driving_notices.reset()
 repeat_frames=[]
 curve_state=replace(braking,deceleration_banner=None,driving_notices=('curve',),curve_approach_speed_kph=55.)
 for now in (1000.,1001.,1002.2,1004.7):
  with patch('time.monotonic',return_value=now):
   ui.render_to_file(curve_state,popup_path)
  if now>1000.:
   with Image.open(popup_path) as frame:
    repeat_frames.append(frame.convert('RGB').crop((155,95,253,181)).tobytes())
 assert repeat_frames[0]!=repeat_frames[1] and repeat_frames[1]==repeat_frames[2]
 add_event('carrotMan',log.Event.new_message(carrotMan={'desiredSource':'vturn','desiredSpeed':60}))
 record['mono']['carrotMan']+=1
 remote.update()
 assert source._with_live_hud_state(cruise).deceleration_banner=='커브 감속 중\\n목표 60 km/h'
 attention_path=popup_path.with_name('hud-driver-attention.png')
 attention=ClusterAlert('전방을 주시하세요','운전자 부주의',size=3,status=2,alert_type='driverDistracted3/permanent')
 texts.clear()
 ui.render_to_file(replace(braking,alert=attention),attention_path)
 assert attention.text1 in texts and attention.text2 in texts and camera_title not in texts
 with Image.open(attention_path) as frame:
  rgb=frame.convert('RGB')
  assert (255,225,91) in rgb.crop((870,20,1050,175)).getdata()
  assert all(rgb.getpixel(p)==(183,0,24) for p in ((0,0),(1919,0),(0,479),(1919,479),(1800,440)))
 # All critical causes and reported sizes preempt every dashboard/popup, not only DM.
 critical_path=popup_path.with_name('hud-critical.png')
 for alert_size in (0,1,2,3):
  critical=ClusterAlert('즉시 직접 운전하세요','조향 제어 연결 오류',size=alert_size,status=2,alert_type='controlsMismatch/immediateDisable')
  texts.clear()
  ui.render_to_file(replace(braking,alert=critical,steering_warning=3,driving_notices=('cutin',)),critical_path)
  assert critical.text1 in texts and critical.text2 in texts
  assert ui._popup_slide._popup is None
  with Image.open(critical_path) as frame:
   rgb=frame.convert('RGB')
   assert all(rgb.getpixel(p)==(183,0,24) for p in ((0,0),(1919,0),(0,479),(1919,479),(1800,440)))
   assert (255,225,91) in rgb.crop((870,20,1050,175)).getdata()
 texts.clear()
 ui.render_to_file(replace(braking,alert=ClusterAlert('','',size=0,status=2)),critical_path)
 assert '즉시 직접 운전하세요' in texts
 for mode,theme in ((0,'dark'),(3,'light'),(8,'light')):
  ui.set_screen_mode(mode)
  ui.set_theme_mode(theme)
  ui.render_to_file(replace(braking,alert=critical),critical_path)
  with Image.open(critical_path) as frame:
   rgb=frame.convert('RGB')
   assert all(rgb.getpixel(p)==(183,0,24) for p in ((0,0),(1919,0),(0,479),(1919,479),(1800,440)))
 ui.set_screen_mode(8)
 ui.set_theme_mode('dark')
 texts.clear()
 long_title='즉시 직접 운전하세요 ' * 20
 long_reason='조향 제어 연결을 확인하세요 ' * 20
 ui.render_to_file(replace(braking,alert=ClusterAlert(long_title,long_reason,size=3,status=2)),critical_path)
 assert any(text.endswith('...') for text in texts)
 # Retain a readable source-reason screenshot, then clear back to the normal dashboard.
 ui.render_to_file(replace(braking,alert=critical),critical_path)
 ui.render_to_file(replace(braking,alert=None),popup_path)
 with Image.open(popup_path) as frame:
  assert frame.convert('RGB').getpixel((1800,440))!=(183,0,24)
 # Atlas rows remain static over time; each row is separately recognizable.
 notice_path=popup_path.with_name('hud-notice-static.png')
 texture_draw=ui._notice_static_texture
 texture_calls=[]
 native_draw=hud_health.rl.draw_texture_pro
 def track_notice(texture,source,destination,*args):
  if texture.id==texture_draw.id:
   texture_calls.append((source.y,(destination.x,destination.y,destination.width,destination.height)))
  return native_draw(texture,source,destination,*args)
 for notice,source_label,row in (('cutin',None,0),('cutinTrack',None,1),('cutinBrake',None,2),
                                 ('leadBrake',None,2),(None,'section',3),(None,'school',4)):
  ui._popup_slide.reset()
  ui._driving_notices.reset()
  is_lead_brake=notice=='leadBrake'
  candidate=replace(state,driving_notices=(notice,) if notice else (),
                    deceleration_banner='구역 감속' if not notice else None,cruise_override_label=source_label,
                    lead_brake_sample=LeadBrakeSample(7,-1.2,-1.4) if is_lead_brake else None)
  samples=[]
  # A lead-brake episode needs continuous evidence and expires after one notice.
  sample_times=(2000.7,2001.0,2001.3) if is_lead_brake else (2001.3,2002.2,2004.7)
  warmup_times=(2000.,2000.2,2000.4) if is_lead_brake else (2000.,)
  for now in (*warmup_times,*sample_times):
   texture_calls.clear()
   with patch('time.monotonic',return_value=now), patch.object(hud_health.rl,'draw_texture_pro',side_effect=track_notice):
    ui.render_to_file(candidate,notice_path)
   if now in sample_times:
    assert len(texture_calls)==1 and texture_calls[0][0]==row*96
    x,y,w,h=texture_calls[0][1]
    assert abs(w-97.2)<1e-3 and abs(h-72.9)<1e-3
    assert 0<=x and y>=82 and x+w<937 and y+h<194
    with Image.open(notice_path) as image:
     crop=image.convert('RGB').crop((int(x),int(y),int(x+w)+1,int(y+h)+1))
     assert len(crop.getcolors(10000))>5
     samples.append(crop.tobytes())
  assert samples[0]==samples[1]==samples[2]
  assert ui._notice_static_texture.id==notice_texture_id
  assert ui._popup_slide._motion_enter==ui._popup_slide._motion_repeat==()
 ui._popup_slide.reset()
 ui._driving_notices.reset()
 camera_state=replace(braking,driving_notices=())
 expired_state=replace(camera_state,deceleration_banner=None)
 with patch('time.monotonic',return_value=1000.):
  ui.render_to_file(camera_state,popup_path)
 for now,visible,at_rest in ((1000.05,True,False),(1000.30,True,True),(1001.29,True,True),
                             (1001.30,True,True),(1001.44,True,False),(1001.53,False,False)):
  texts.clear()
  with patch('time.monotonic',return_value=now):
   ui.render_to_file(expired_state,popup_path)
  assert (camera_title in texts)==visible, (now,texts)
  with Image.open(popup_path) as frame:
   pixel=frame.convert('RGB').getpixel((315,175))
   assert (max(abs(a-b) for a,b in zip(pixel,(31,70,143),strict=True))<=2)==at_rest, (now,pixel)
finally:
 ui.close()
assert ui._telemetry_font is None and not ui._window_open and ui._camera_static_texture is None and ui._notice_static_texture is None
'''


def main(argv=None):
  if not __debug__:
    raise RuntimeError('Validation requires assertions; do not run Python with -O')
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument('--model', required=True)
  parser.add_argument('--bundle', type=Path, required=True)
  parser.add_argument('--output', type=Path, required=True)
  parser.add_argument('--snapshot', type=Path, help='Use an already generated synthetic HUD fixture (for Windows native rendering)')
  args = parser.parse_args(argv)
  if Path('/TICI').exists() or Path('/etc/nv_tegra_release').exists():
    raise RuntimeError('Run native package validation on a PC')
  sys.path[:0] = list(map(str, [ROOT, ROOT / 'third_party/jetlink', ROOT / 'tools/jetlink',
                              ROOT / 'openpilot/selfdrive/carrot/cluster']))
  from openpilot.common import big_model_catalog as catalog
  if args.model not in catalog.available():
    raise ValueError('Unknown or unpaired PV5 model')
  release, spec = catalog.usb_release(args.model), catalog.model_spec(args.model)
  args.output = args.output.resolve()
  args.output.mkdir(parents=True, exist_ok=True)
  (args.output / 'bundle-check.json').unlink(missing_ok=True)
  with args.bundle.open('rb') as f:
    digest = hashlib.file_digest(f, 'sha256').hexdigest()
  if (digest, args.bundle.stat().st_size) != (release['bundle']['sha256'], release['bundle']['size']):
    raise ValueError('Archive is not the pinned published PV5 package')
  if args.snapshot:
    if args.snapshot.stat().st_size > 96 * 1024:
      raise ValueError('Oversized synthetic snapshot')
    record = json.loads(args.snapshot.read_text(encoding='utf-8'))
  else:
    from jetlink.spec import ModelSpec
    from openpilot.cereal import log
    from test_pv5_model_integration import offset_scenario
    # Exercise legacy status decoding without reviving the retired controller.
    now = 106.
    model = offset_scenario(ModelSpec.from_dict(spec), .65)
    car = log.Event.new_message(carState={'canValid': True, 'gearShifter': 'drive', 'vEgo': 20.})
    controls = log.Event.new_message(controlsState={'pv5LaneCenterStatus': 'correcting', 'pv5LaneCenterFraction': .5})
    controls.controlsState.lateralControlState.init('angleState')
    controls.controlsState.desiredCurvature = .002
    events = {'modelV2': model, 'carState': car, 'controlsState': controls,
              'deviceState': log.Event.new_message(deviceState={'started': True}),
              'carControl': log.Event.new_message(carControl={'latActive': True})}
    record = dict(version=1, sent=now, params={}, received=dict.fromkeys(events, now),
                  valid=dict.fromkeys(events, True), alive=dict.fromkeys(events, True),
                  mono=dict.fromkeys(events, int(now*1e9)),
                  events={name: base64.b64encode(event.to_bytes()).decode() for name, event in events.items()})
  fixture = args.output / 'synthetic-hud-input.json'
  fixture.write_text(json.dumps(record), encoding='utf-8')
  with tempfile.TemporaryDirectory(prefix='pv5-native-bundle-') as temporary:
    root = Path(temporary)
    with tarfile.open(args.bundle) as archive:
      members = archive.getmembers()
      if (sum(m.size for m in members) > 512 << 20 or any(not (m.isfile() or m.isdir() or m.issym()) or
          Path(m.name).is_absolute() or m.name.startswith('/') or '..' in Path(m.name).parts for m in members)):
        raise ValueError('Unexpected archive members')
      for member in members:
        if member.issym() and (Path(member.linkname).is_absolute() or
            not (root / member.name).parent.joinpath(member.linkname).resolve().is_relative_to(root.resolve())):
          raise ValueError('Archive link escapes package')
      archive.extractall(root, filter='data')
    if (root / 'SOURCE_COMMIT').read_text().strip() != release['source_commit']:
      raise ValueError('Package source identity mismatch')
    for name in ('cinque_v2.json', 'jetson_model.json'):
      if json.loads((root / 'openpilot/selfdrive/modeld/jetlink' / name).read_text()) != spec:
        raise ValueError('Package model pin mismatch')
    # Drop checkout imports; retain externally installed/test dependencies only.
    deps = [p for p in sys.path if p and not Path(p).resolve().is_relative_to(ROOT)]
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1',
               PYTHONPATH=os.pathsep.join(map(str, [root, root / 'tools/jetlink', root / 'third_party/jetlink',
                   root / 'openpilot/selfdrive/carrot/cluster', *deps])))
    env.pop('CARROT_PERF_DIAGNOSTICS', None)
    for command in ([sys.executable, '-P', str(root / 'tools/jetlink/server.py'), '--check-imports'],
                    [sys.executable, '-P', '-c', PROBE, str(fixture), str(root / 'hud-native.png')]):
      result = subprocess.run(command, cwd=root, env=env, timeout=60, capture_output=True)
      if result.returncode:
        raise RuntimeError('Isolated package probe failed: ' +
                           result.stderr.decode('utf-8', errors='replace')[-2000:])
    # Native raylib cannot export to all Unicode paths on Windows.
    shutil.copyfile(root / 'hud-native.png', args.output / 'hud.png')
    shutil.copyfile(root / 'hud-popup.png', args.output / 'hud-popup.png')
    shutil.copyfile(root / 'hud-camera-decel.png', args.output / 'hud-camera-decel.png')
    shutil.copyfile(root / 'hud-driver-attention.png', args.output / 'hud-driver-attention.png')
    shutil.copyfile(root / 'hud-critical.png', args.output / 'hud-critical.png')
    shutil.copyfile(root / 'hud-notice-static.png', args.output / 'hud-notice-static.png')
    for color in ('white', 'orange', 'red'):
      shutil.copyfile(root / f'hud-ms-{color}.png', args.output / f'hud-ms-{color}.png')
    shutil.copyfile(root / 'hud-battery-temperatures.png', args.output / 'hud-battery-temperatures.png')
    shutil.copyfile(root / 'hud-battery-temperatures-light.png', args.output / 'hud-battery-temperatures-light.png')
    for name in ('hud-trip-soc-driving.png', 'hud-trip-soc-waiting.png', 'hud-cell-profile-stationary.png'):
      shutil.copyfile(root / name, args.output / name)
  report = dict(model=args.model, model_sha256=spec['sha256'], package_source=release['source_commit'],
                bundle_sha256=digest, isolated_imports=True, native_hud_render=True,
                center_and_lane_snapshot=True, lane_edge_wording=True, inference_readout=True, comma_drop_readout=True, battery_temperature_pair=True, coolant_temperature_colors=True, repeating_dot_motion=True, static_camera_icon=True, static_notice_icons=True, large_popup_icons=True, critical_fullscreen=True, driving_popup=True, driving_notices=True,
                continuous_cutin_notices=False, confirmed_cutin_alert=True, legacy_notice_render_compatible=True,
                deceleration_details=True, driver_attention_icon=True, popup_hold=True, popup_exit=True,
                condition_driven_popups=True, steering_angle_limit=True,
                telemetry_gap_in_place=True, trip_soc_chart=True, cell_voltage_profile=True, module_temperature_profile=True,
                can_soc_235=True, can_live_pack_power=True,
                diagnostics_off=True, physical_device_tested=False,
                fixture_scope='synthetic eligible lane/control state; real schema, remote adapter and native renderer')
  (args.output / 'bundle-check.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
  print(json.dumps(report))
  return 0


if __name__ == '__main__':
  raise SystemExit(main())
