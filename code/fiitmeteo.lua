-- install: copy this file to Personal Lua Plugins folder
-- (Wireshark => About Wireshark => Folders), then Analyze => Reload Lua Plugins

local PORT = 9000  -- UDP port of the server

local fiit = Proto("fiitmeteo", "FIITMeteo Protocol")

-- same order in binary_protocol.py (index = number that is sent)
local MESSAGE_TYPES = { [0] = "REGISTER", [1] = "ACK", [2] = "REJECT", [3] = "DATA", [4] = "RETRANSMIT", [5] = "KEEPALIVE" }
local SENSOR_TYPES = { [0] = "ThermoNode", [1] = "WindSense", [2] = "RainDetect", [3] = "AirQuality" }
local ID_PREFIXES = { [0] = "T", [1] = "W", [2] = "R", [3] = "A" }
local REASONS = { [0] = "INVALID_TOKEN", [1] = "DUPLICATE_ID", [2] = "UNKNOWN_SENSOR_TYPE", [3] = "MALFORMED" }

-- name, minimum, maximum, decimals (same SENSOR_PARAMS in binary_protocol.py)
local SENSOR_PARAMS = {
    [0] = { { "temperature", -50.0, 60.0, 1 }, { "humidity", 0.0, 100.0, 1 }, { "dew_point", -50.0, 60.0, 1 }, { "pressure", 800.0, 1100.0, 2 } },
    [1] = { { "wind_speed", 0.0, 50.0, 1 }, { "wind_gust", 0.0, 70.0, 1 }, { "wind_direction", 0, 359, 0 }, { "turbulence", 0.0, 1.0, 1 } },
    [2] = { { "rainfall", 0.0, 500.0, 1 }, { "soil_moisture", 0.0, 100.0, 1 }, { "flood_risk", 0, 3, 0 }, { "rain_duration", 0, 60, 0 } },
    [3] = { { "co2", 300, 5000, 0 }, { "ozone", 0.0, 500.0, 1 }, { "air_quality_index", 0, 500, 0 } },
}

local CRC_SIZE = 4  -- bytes, CRC-32 end of every message

-- header: the first 2 bytes hold 4 fields, mask shows which bits
local f_type = ProtoField.uint16("fiitmeteo.type", "Type", base.DEC, MESSAGE_TYPES, 0xE000) -- 1110 0000 0000 0000: 3 bits
local f_flags = ProtoField.uint16("fiitmeteo.flags", "Flags (reserved)", base.HEX, nil, 0x1E00) -- 0001 1110 0000 0000: 4 bits
local f_sensor_type = ProtoField.uint16("fiitmeteo.sensor_type", "Sensor type", base.DEC, SENSOR_TYPES, 0x0180) -- 0000 0001 1000 0000: 2 bits
local f_sensor_num = ProtoField.uint16("fiitmeteo.sensor_num", "Sensor number", base.DEC, nil, 0x007F) -- 0000 0000 0111 1111: 7 bits
local f_sensor_id = ProtoField.string("fiitmeteo.sensor_id", "Sensor ID")
local f_seq = ProtoField.uint16("fiitmeteo.seq", "Seq", base.DEC) -- 1111 1111 1111 1111: 16 bits

-- body
local f_token = ProtoField.uint32("fiitmeteo.token", "Token", base.HEX) -- 0xFFFFFFFF: 32 bits
local f_ack_for = ProtoField.uint16("fiitmeteo.ack_for", "ACK for seq", base.DEC) -- 0xFFFF: 16 bits
local f_reject_for = ProtoField.uint16("fiitmeteo.reject_for", "Reject for seq", base.DEC) -- 0xFFFF: 16 bits
local f_reason = ProtoField.uint8("fiitmeteo.reason", "Reason", base.DEC, REASONS, 0xC0) -- 1100 0000: 2 bits
local f_retransmit_seq = ProtoField.uint16("fiitmeteo.retransmit_seq", "Retransmit seq", base.DEC) -- 0xFFFF: 16 bits
local f_crc = ProtoField.uint32("fiitmeteo.crc", "CRC-32", base.HEX) -- 0xFFFFFFFF: 32 bits

local all_fields = { f_type, f_flags, f_sensor_type, f_sensor_num, f_sensor_id, f_seq, f_token, f_ack_for, f_reject_for, f_reason, f_retransmit_seq, f_crc }

-- one field for every sensor value, so we can filter: fiitmeteo.temperature > 30
local value_fields = {}
for _, params in pairs(SENSOR_PARAMS) do
    for _, param in ipairs(params) do
        local name = param[1]
        value_fields[name] = ProtoField.double("fiitmeteo." .. name, name)
        table.insert(all_fields, value_fields[name])
    end
end
fiit.fields = all_fields

-- how many bits a value needs (same value_bits in binary_protocol.py)
local function value_bits(minimum, maximum, decimals)
    local biggest = math.floor((maximum - minimum) * 10 ^ decimals + 0.5)
    local bits = 0
    while 2 ^ bits <= biggest do
        bits = bits + 1
    end
    return bits
end

-- whole number from the packet => real value: 713 => 21.3
local function int_to_value(number, minimum, decimals)
    if decimals == 0 then
        return minimum + number
    end
    local factor = 10 ^ decimals
    return math.floor((minimum + number / factor) * factor + 0.5) / factor
end

function fiit.dissector(buffer, pinfo, tree)
    local length = buffer:len()
    if length < 4 + CRC_SIZE then
        return 0
    end

    pinfo.cols.protocol = "FIITMeteo"
    local subtree = tree:add(fiit, buffer(), "FIITMeteo Protocol")

    -- header: 4 bytes
    -- bitfield(start, count): read count bits from bit number start
    local type_code = buffer(0, 2):bitfield(0, 3) -- bits 0-2
    local sensor_type = buffer(0, 2):bitfield(7, 2) -- bits 7-8 (bits 3-6 are flags)
    local sensor_num = buffer(0, 2):bitfield(9, 7) -- bits 9-15
    local seq = buffer(2, 2):uint()
    local message_type = MESSAGE_TYPES[type_code] or ("UNKNOWN(" .. type_code .. ")")
    local sensor_id = string.format("%s-%02d", ID_PREFIXES[sensor_type], sensor_num)

    local header = subtree:add(fiit, buffer(0, 4), "Header")
    header:add(f_type, buffer(0, 2))
    header:add(f_flags, buffer(0, 2))
    header:add(f_sensor_type, buffer(0, 2))
    header:add(f_sensor_num, buffer(0, 2))
    header:add(f_sensor_id, buffer(0, 2), sensor_id)
    header:add(f_seq, buffer(2, 2))

    local info = string.format("%s %s seq=%d", message_type, sensor_id, seq)

    -- body: depends on the type
    if message_type == "REGISTER" then
        subtree:add(fiit, buffer(0, 2), "Register as " .. SENSOR_TYPES[sensor_type])
    elseif message_type == "ACK" then
        subtree:add(f_token, buffer(4, 4))
        subtree:add(f_ack_for, buffer(8, 2))
        info = info .. " ack_for=" .. buffer(8, 2):uint()
    elseif message_type == "REJECT" then
        subtree:add(f_reject_for, buffer(4, 2))
        subtree:add(f_reason, buffer(6, 1))
        local reason = REASONS[buffer(6, 1):bitfield(0, 2)]  -- first 2 bits of byte 6
        info = info .. " reject_for=" .. buffer(4, 2):uint() .. " " .. reason
    elseif message_type == "DATA" then
        subtree:add(f_token, buffer(4, 4))
        local values = subtree:add(fiit, buffer(8, length - 8 - CRC_SIZE), "Values (" .. SENSOR_TYPES[sensor_type] .. ")")
        local body = buffer(0, length - CRC_SIZE)
        local position = 64 -- values start after header (32 bits) + token (32 bits)
        for _, param in ipairs(SENSOR_PARAMS[sensor_type]) do
            local name, minimum, maximum, decimals = param[1], param[2], param[3], param[4]
            local bits = value_bits(minimum, maximum, decimals)
            local number = body:bitfield(position, bits) -- read "bits" bits from this position
            local value = int_to_value(number, minimum, decimals)
            local first_byte = position // 8 -- bytes where this value is
            local last_byte = (position + bits - 1) // 8
            values:add(value_fields[name], buffer(first_byte, last_byte - first_byte + 1), value)
                  :append_text(string.format(" (%d bits, raw %d)", bits, number))
            position = position + bits
        end
    elseif message_type == "RETRANSMIT" then
        subtree:add(f_retransmit_seq, buffer(4, 2))
        info = info .. " retransmit_seq=" .. buffer(4, 2):uint()
    elseif message_type == "KEEPALIVE" then
        subtree:add(f_token, buffer(4, 4))
    end

    -- CRC: last 4 bytes
    subtree:add(f_crc, buffer(length - CRC_SIZE, CRC_SIZE))

    pinfo.cols.info = info
    return length
end

DissectorTable.get("udp.port"):add(PORT, fiit)
